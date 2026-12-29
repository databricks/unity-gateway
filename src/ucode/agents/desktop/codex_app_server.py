"""Thread-bound controls on Desktop's existing native app-server stdio connection."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from ucode import config_io, launcher, managed_config, tls, workspace
from ucode.agents.desktop import codex_routing
from ucode.agents.desktop.codex_diagnostics import (
    ACTIONS,
    METHODS,
    ROOT_SETTINGS,
    SESSION_ROOT_ENV,
    AdapterDiagnostics,
    DesktopControlError,
    SettingsActivity,
    argument_shape,
    error_kind,
    error_reason,
)
from ucode.codex_args import codex_command_index
from ucode.constants import ENABLE_SUBAGENT_ROUTING_ENV_VAR, SMART_ROUTING_CONFIG_KEYS
from ucode.custom_oauth import state_cli_profile
from ucode.os_compatibility import subprocess_cross_os
from ucode.skills import SMART_ROUTER_SKILL, install_skill
from ucode.smart_routing import codex_routing as routing_client
from ucode.smart_routing import config, routing, session_env
from ucode.smart_routing.codex_metadata import RoutingMetadata
from ucode.smart_routing.codex_smart_router import CodexSmartRouter, ThreadOwnership
from ucode.smart_routing.prompt_route import router_hook_token_with_deadline
from ucode.ui import print_warning_err

NATIVE_CLI_ENV = "UG_CODEX_DESKTOP_NATIVE_CLI"
_ATTRIBUTION_KEYS = frozenset({"smart_router_state", "smart_router_recipe_name"})
_THREAD_METHODS = frozenset({"thread/start", "thread/resume", "thread/fork"})
CLIENT_DRAIN_TIMEOUT_SECONDS = 5


def thread_controls(root: Path, thread_id: object) -> Path:
    if not isinstance(thread_id, str):
        raise DesktopControlError(
            "invalid_thread_id", "Desktop did not supply a valid thread ID; start a new chat."
        )
    try:
        canonical = str(UUID(thread_id))
    except (ValueError, AttributeError) as exc:
        raise DesktopControlError(
            "invalid_thread_id", "Desktop did not supply a valid thread ID; start a new chat."
        ) from exc
    if canonical != thread_id:
        raise DesktopControlError(
            "invalid_thread_id", "Desktop did not supply a canonical thread ID; start a new chat."
        )
    return root / canonical / "env.json"


def controls_for_thread(root: Path, thread_id: object) -> Path:
    controls = thread_controls(root, thread_id)
    binding = controls.with_name("root.json")
    if binding.exists():
        controls = thread_controls(root, json.loads(binding.read_bytes())["root"])
    if not controls.is_file():
        raise DesktopControlError(
            "missing_context",
            "Desktop session context is unavailable; start a new chat through ug.",
        )
    return controls


def _check_cwd(cwd: object) -> Path:
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        raise DesktopControlError(
            "cwd_missing", "Desktop did not identify this chat's workspace; reopen the workspace."
        )
    path = Path(cwd).resolve()
    home = codex_routing._home()
    if any(
        (parent / ".codex" / "config.toml").exists()
        for parent in (path, *path.parents)
        if parent / ".codex" != home
    ):
        raise DesktopControlError(
            "project_override",
            "Desktop session controls cannot verify project Codex provider overrides. "
            "Use a workspace without .codex/config.toml or launch through ug codex.",
        )
    return path


@dataclass
class _Thread:
    router: CodexSmartRouter
    metadata: RoutingMetadata
    cwd: Path


@dataclass
class _PendingThread:
    request: dict
    cwd: Path
    router: CodexSmartRouter
    directory: Path | None = None


class DesktopControls:
    def __init__(
        self,
        root: Path,
        state: dict,
        policy: dict,
        settings: dict,
        models: list[str],
        *,
        diagnostics: AdapterDiagnostics | None = None,
    ):
        self.root = root
        self.state = state
        self.policy = policy
        self.settings = settings
        self.models = models
        self.threads: dict[str, _Thread] = {}
        self.children: dict[str, str] = {}
        self.unavailable: set[str] = set()
        self.foreign: set[str] = set()
        self.pending: dict[str | int, _PendingThread] = {}
        self.foreign_pending: set[str | int] = set()
        self.validation_tasks: dict[str, asyncio.Task[None]] = {}
        self.environment = dict(os.environ)
        self.revision = config.selected_version(self.environment)
        config.apply_config(self.environment, agent="codex")
        if not self.revision and ENABLE_SUBAGENT_ROUTING_ENV_VAR not in self.environment:
            self.environment[ENABLE_SUBAGENT_ROUTING_ENV_VAR] = "1"
        self.recipe = routing.configured_router_name()
        self.diagnostics = diagnostics if diagnostics is not None else AdapterDiagnostics()
        self.client_methods: set[str] = set()
        self.settings_activity = SettingsActivity()

    def _record_client_method(
        self, method: object, *, experimental_api: bool | None = None
    ) -> None:
        if not isinstance(method, str):
            return
        known = method if method in METHODS else "other"
        if known in self.client_methods:
            return
        self.client_methods.add(known)
        fields: dict[str, object] = {"method": known}
        if experimental_api is not None:
            fields["experimental_api"] = experimental_api
        self.diagnostics.emit("client_method", **fields)

    def _record_injection(
        self, router: CodexSmartRouter, request_id: str | int, before: object, after: object
    ) -> None:
        owns = router.thread_requests.get(request_id)
        self.diagnostics.emit(
            "tool_injection",
            ownership="adapter" if owns is True else "caller" if owns is False else "unknown",
            tool_count_before=min(len(before), 256) if isinstance(before, list) else 0,
            tool_count_after=min(len(after), 256) if isinstance(after, list) else 0,
        )

    @staticmethod
    def _tool_action(params: dict) -> str:
        arguments = params.get("arguments")
        action = arguments.get("action") if isinstance(arguments, dict) else None
        return action if isinstance(action, str) and action in ACTIONS else "other"

    def _forget_binding(self, thread_id: str) -> None:
        proof = thread_controls(self.root, thread_id).with_name(codex_routing.BINDING_PROOF_FILE)
        with contextlib.suppress(OSError):
            proof.unlink(missing_ok=True)

    def check_binding(self) -> None:
        state = codex_routing._desktop_state()
        policy = managed_config.load_managed_state(workspace.state_workspace_key(state)) or {}
        if state != self.state or policy != self.policy:
            raise DesktopControlError(
                "workspace_changed",
                "The configured workspace changed. Quit Desktop and relaunch with ug.",
            )
        current, _, _ = codex_routing._configuration(state, policy, resolved_models=self.models)
        current_binding = codex_routing.binding_settings(current)
        launch_binding = codex_routing.binding_settings(self.settings)
        if current_binding != launch_binding:
            for key in dict.fromkeys((*current_binding, *launch_binding)):
                if (
                    key not in current_binding
                    or key not in launch_binding
                    or current_binding[key] != launch_binding[key]
                ):
                    self.diagnostics.emit(
                        "error",
                        error_kind="value",
                        error_reason="settings_changed",
                        ownership="unknown",
                        setting=key if key in ROOT_SETTINGS else "other",
                    )
            raise DesktopControlError(
                "settings_changed", "Codex settings changed. Quit Desktop and relaunch with ug."
            )

    def validate(self) -> dict[str, Any]:
        self.check_binding()
        deadline = time.monotonic() + routing.SPAWN_ROUTE_BUDGET_S
        token = router_hook_token_with_deadline(
            self.state["workspace"],
            state_cli_profile(self.state),
            bool(self.state.get("use_pat")),
            deadline,
        )
        if not token:
            raise RuntimeError(
                "Desktop route validation needs gateway authentication. Run ug login."
            )
        return routing_client.validate_codex_model_list(self.state["workspace"], token, self.models)

    def _router(self, controls: Path) -> CodexSmartRouter:
        router = CodexSmartRouter(controls, self.validate, require_selected_skill=False)
        router.environment = {**self.environment, session_env.SESSION_ENV_VAR: str(controls)}
        return router

    async def before_client(self, message: dict) -> None:
        method, params = message.get("method"), message.get("params")
        if method != "initialize":
            self._record_client_method(method)
        self.settings_activity.request(message, self.diagnostics)
        if not isinstance(params, dict):
            if method == "initialize":
                self._record_client_method(method, experimental_api=False)
            return
        if method == "initialize":
            capabilities = params.setdefault("capabilities", {})
            if isinstance(capabilities, dict):
                capabilities["experimentalApi"] = True
            self._record_client_method(
                method,
                experimental_api=isinstance(capabilities, dict)
                and capabilities.get("experimentalApi") is True,
            )
            return
        request_id = message.get("id")
        if method in _THREAD_METHODS and isinstance(request_id, (str, int)):
            source_thread = params.get("threadId")
            if source_thread in self.foreign:
                return
            if method == "thread/start":
                native_cwd = params.get("cwd")
                if isinstance(native_cwd, str) and Path(native_cwd).is_absolute():
                    try:
                        _check_cwd(native_cwd)
                    except DesktopControlError as exc:
                        if exc.reason != "project_override":
                            raise
                        print_warning_err(
                            "Codex Desktop is starting this chat with project-level Codex settings; "
                            "Unity Gateway session controls are unavailable for it."
                        )
                        self.foreign_pending.add(request_id)
                        return
            if method == "thread/resume" and source_thread not in self.threads:
                if isinstance(source_thread, str):
                    self.foreign.add(source_thread)
                    self.diagnostics.emit("registration", registration="caller", ownership="caller")
                    return
            tools = params.get("dynamicTools")
            if isinstance(tools, list) and any(
                isinstance(tool, dict) and tool.get("name") == "ug_smart_router" for tool in tools
            ):
                router = self._router(self.root / "unused")
                router.before_tui(message)
                self._record_injection(router, request_id, tools, params.get("dynamicTools"))
                self.pending[request_id] = _PendingThread(message, Path.cwd(), router)
                return
            if method != "thread/start" and source_thread not in self.threads:
                raise DesktopControlError(
                    "unknown_resume",
                    "This chat was not started by the current Desktop integration. "
                    "Start a new chat through ug; no routing settings changed.",
                )
            self.check_binding()
            if "smart_router_state" in self.settings.get("responses_api_metadata", {}):
                raise DesktopControlError(
                    "static_state",
                    "A static responses_api_metadata.smart_router_state overrides session attribution. "
                    "Remove that static setting, then relaunch Desktop through ug.",
                )
            configured_recipe = self.settings.get("responses_api_metadata", {}).get(
                "smart_router_recipe_name"
            )
            if configured_recipe and configured_recipe != self.recipe:
                raise DesktopControlError(
                    "static_recipe",
                    "Static smart_router_recipe_name conflicts with this launch's recipe. "
                    "Remove that static setting, then relaunch Desktop through ug.",
                )
            native_cwd = params.get("cwd")
            if native_cwd is None and source_thread in self.threads:
                native_cwd = str(self.threads[source_thread].cwd)
            try:
                cwd = _check_cwd(native_cwd)
            except DesktopControlError as exc:
                if exc.reason != "project_override":
                    raise
                print_warning_err(
                    "Codex Desktop is starting this chat with project-level Codex settings; "
                    "Unity Gateway session controls are unavailable for it."
                )
                if method == "thread/start" and isinstance(request_id, (str, int)):
                    self.foreign_pending.add(request_id)
                elif isinstance(source_thread, str):
                    self._forget_binding(source_thread)
                    self.threads.pop(source_thread, None)
                    self.children.pop(source_thread, None)
                    self.unavailable.discard(source_thread)
                    self.foreign.add(source_thread)
                else:
                    raise
                return
            if params.get("modelProvider") not in (None, "Databricks"):
                raise DesktopControlError(
                    "model_provider",
                    "Desktop session controls require the configured Databricks provider.",
                )
            overrides = params.get("config") or {}
            if not isinstance(overrides, dict) or any(
                key in {"profile", "hooks"}
                or key.startswith(("model_provider", "profiles.", "hooks."))
                for key in overrides
            ):
                raise DesktopControlError(
                    "request_overrides",
                    "Desktop session controls cannot verify provider or hook overrides.",
                )
            metadata = self.settings.get("responses_api_metadata", {})
            extra_metadata = overrides.get("responses_api_metadata", {})
            if not isinstance(metadata, dict) or not isinstance(extra_metadata, dict):
                raise DesktopControlError(
                    "metadata_type", "Desktop session attribution requires a metadata object."
                )
            metadata = {**metadata, **extra_metadata}
            # Static product metadata wins over per-turn patches in Codex core.
            metadata = {
                **{key: value for key, value in metadata.items() if key not in _ATTRIBUTION_KEYS},
                "smart_router_recipe_name": self.recipe,
            }
            overrides = {
                key: value
                for key, value in overrides.items()
                if key not in {f"responses_api_metadata.{name}" for name in _ATTRIBUTION_KEYS}
            }
            params["config"] = {
                **overrides,
                "responses_api_metadata": metadata,
                "features.multi_agent_v2.enabled": True,
                "features.multi_agent_v2.non_code_mode_only": False,
            }
            provisional = self.root / f"pending-{uuid4().hex}"
            provisional.mkdir()
            with contextlib.ExitStack() as cleanup:
                cleanup.callback(shutil.rmtree, provisional, ignore_errors=True)
                controls = session_env.start_session(env={}, directory=provisional)
                if method == "thread/fork":
                    source = self.threads[source_thread].router
                    environment = session_env.effective_environment(
                        source.environment, agent="codex", strict=True
                    )
                    session_env.set_session_environment(
                        {
                            key: value
                            for key, value in environment.items()
                            if key in SMART_ROUTING_CONFIG_KEYS
                        },
                        env={session_env.SESSION_ENV_VAR: str(controls)},
                    )
                router = self._router(controls)
                router.before_tui(message)
                self._record_injection(router, request_id, tools, params.get("dynamicTools"))
                self.pending[request_id] = _PendingThread(message, cwd, router, provisional)
                cleanup.pop_all()
            return
        if method not in ("turn/start", "turn/steer"):
            return
        thread_id = params.get("threadId")
        if thread_id in self.foreign:
            return
        context = self.threads.get(thread_id) if isinstance(thread_id, str) else None
        if context is None:
            raise DesktopControlError(
                "missing_context",
                "Desktop session context is unavailable. Quit Desktop, launch with "
                "ug chatgpt-desktop and start a new chat. No routing settings changed.",
            )
        self.check_binding()
        if validation := self.validation_tasks.get(thread_id):
            await validation
            self.validation_tasks.pop(thread_id, None)
            context = self.threads.get(thread_id)
            if context is None:
                raise DesktopControlError(
                    "missing_context",
                    "Desktop session context is unavailable. Quit Desktop, launch with "
                    "ug chatgpt-desktop and start a new chat. No routing settings changed.",
                )
        native_cwd = params.get("cwd")
        if _check_cwd(str(context.cwd) if native_cwd is None else native_cwd) != context.cwd:
            raise DesktopControlError(
                "cwd_changed", "This chat's workspace changed; start a new chat in that workspace."
            )
        if params.get("modelProvider") not in (None, "Databricks"):
            raise DesktopControlError(
                "model_provider",
                "Desktop session controls require the configured Databricks provider.",
            )
        context.router.before_tui(message)
        await context.metadata.before_tui(message)
        if method == "turn/start":
            texts = [
                item.get("text", "") for item in params.get("input", []) if isinstance(item, dict)
            ]
            session_env.write_latest_user_instruction(context.router.controls, "\n".join(texts))

    def _parent_root(self, thread: dict) -> str | None:
        source = thread.get("source")
        subagent = source.get("subAgent") if isinstance(source, dict) else None
        spawned = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
        parent = thread.get("parentThreadId") or (
            spawned.get("parent_thread_id") if isinstance(spawned, dict) else None
        )
        if not isinstance(parent, str):
            return None
        return parent if parent in self.threads else self.children.get(parent)

    async def _validate_fresh_thread(self, thread_id: str, router: CodexSmartRouter) -> None:
        try:
            verdict = await asyncio.to_thread(router.check_model_list, thread_id)
            if verdict["routing_disabled"] and session_env.session_routing_enabled(router.controls):
                session_env.disable_session_routing(env=router.environment)
        except Exception as exc:  # noqa: BLE001 -- Keep validation failures from closing Desktop.
            self.diagnostics.emit(
                "error",
                error_kind=error_kind(exc),
                error_reason=error_reason(exc),
                ownership="unavailable",
            )
            self._forget_binding(thread_id)
            self.unavailable.add(thread_id)
            self.threads.pop(thread_id, None)
            self.diagnostics.emit(
                "registration", registration="unavailable", ownership="unavailable"
            )

    async def observe(self, message: dict) -> None:
        self.settings_activity.response(message, self.diagnostics)
        pending = self.pending.get(message.get("id")) if message.get("method") is None else None
        try:
            await self._observe(message)
        except (OSError, RuntimeError, ValueError) as exc:
            self.diagnostics.emit(
                "error",
                error_kind=error_kind(exc),
                error_reason=error_reason(exc),
                ownership="unknown",
            )
            params = message.get("params")
            params = params if isinstance(params, dict) else {}
            result = message.get("result")
            result = result if isinstance(result, dict) else {}
            thread = result.get("thread") or params.get("thread") or {}
            thread = thread if isinstance(thread, dict) else {}
            thread_id = thread.get("id") or params.get("threadId")
            if not isinstance(thread_id, str) or thread_id in self.foreign:
                return
            try:
                thread_controls(self.root, thread_id)
            except ValueError:
                return
            owned = thread_id in self.threads or self._parent_root(thread) is not None
            if pending is not None:
                owned = pending.router.threads.get(thread_id) is ThreadOwnership.ROOT
            if owned:
                self._forget_binding(thread_id)
                self.unavailable.add(thread_id)
                self.threads.pop(thread_id, None)
                self.children.pop(thread_id, None)
                self.diagnostics.emit(
                    "registration", registration="unavailable", ownership="unavailable"
                )
        finally:
            if pending is not None and pending.directory is not None:
                shutil.rmtree(pending.directory, ignore_errors=True)

    async def _observe(self, message: dict) -> None:
        params = message.get("params")
        if message.get("method") == "thread/started" and isinstance(params, dict):
            thread = params.get("thread")
            if isinstance(thread, dict):
                root_id = self._parent_root(thread)
                if root_id is not None and isinstance(thread.get("id"), str):
                    controls = thread_controls(self.root, thread["id"])
                    controls.parent.mkdir(mode=0o700, exist_ok=True)
                    config_io.atomic_write_json(controls.with_name("root.json"), {"root": root_id})
                    self.children[thread["id"]] = root_id
                    self.diagnostics.emit("registration", registration="child", ownership="child")
        request_id = message.get("id")
        if message.get("method") is None and request_id in self.foreign_pending:
            self.foreign_pending.remove(request_id)
            result = message.get("result")
            thread = result.get("thread") if isinstance(result, dict) else None
            thread_id = thread.get("id") if isinstance(thread, dict) else None
            if isinstance(thread_id, str):
                self.foreign.add(thread_id)
                self.diagnostics.emit("registration", registration="caller", ownership="caller")
            return
        if message.get("method") is None and request_id in self.pending:
            pending = self.pending.pop(request_id)
            request, cwd, router = pending.request, pending.cwd, pending.router
            router.observe(message)
            if not router.threads:
                self.diagnostics.emit(
                    "registration",
                    registration="error" if "error" in message else "unmatched",
                    ownership="unknown",
                )
            for thread_id, ownership in router.threads.items():
                if ownership is ThreadOwnership.CALLER:
                    self._forget_binding(thread_id)
                    self.foreign.add(thread_id)
                    self.diagnostics.emit("registration", registration="caller", ownership="caller")
                    continue
                if ownership is not ThreadOwnership.ROOT:
                    continue
                result = message.get("result", {})
                try:
                    native_cwd = _check_cwd(result.get("cwd"))
                except ValueError:
                    native_cwd = None
                if result.get("modelProvider") != "Databricks" or native_cwd != cwd:
                    self._forget_binding(thread_id)
                    self.unavailable.add(thread_id)
                    self.diagnostics.emit(
                        "registration", registration="unavailable", ownership="unavailable"
                    )
                    continue
                controls = thread_controls(self.root, thread_id)
                controls.parent.mkdir(mode=0o700, exist_ok=True)
                fresh = not controls.exists()
                if not fresh:
                    # Resume keeps this launch's explicit choice.
                    router.controls = controls
                else:
                    router.controls.replace(controls)
                    router.controls = controls
                    if request["method"] != "thread/fork" and not codex_routing.enabled(
                        self.state, self.policy
                    ):
                        session_env.disable_session_routing(
                            env={session_env.SESSION_ENV_VAR: str(controls)}
                        )
                router.environment[session_env.SESSION_ENV_VAR] = str(controls)
                if fresh and self.revision:
                    session_env.record_session_revision(self.revision, env=router.environment)
                metadata = RoutingMetadata(controls, lambda _: None)
                self.check_binding()
                codex_routing.write_binding_proof(
                    controls, cwd, self.state, self.policy, self.settings, self.models
                )
                self.threads[thread_id] = _Thread(router, metadata, cwd)
                if fresh and session_env.session_routing_enabled(controls):
                    self.validation_tasks[thread_id] = asyncio.create_task(
                        self._validate_fresh_thread(thread_id, router)
                    )
                self.diagnostics.emit("registration", registration="ready", ownership="adapter")
            return
        for context in self.threads.values():
            context.router.observe(message)
            context.metadata.observe(message)

    def handles_tool_call(self, message: dict) -> bool:
        params = message.get("params")
        if (
            message.get("method") != "item/tool/call"
            or not isinstance(message.get("id"), (str, int))
            or not isinstance(params, dict)
            or not isinstance(params.get("threadId"), str)
            or not isinstance(params.get("turnId"), str)
            or params.get("tool") != "ug_smart_router"
            or params.get("namespace") not in (None, "")
        ):
            return False
        context = self.threads.get(params["threadId"])
        return params["threadId"] in self.unavailable or (
            context is not None and context.router.handles(message)
        )

    async def tool_call(self, message: dict) -> dict | None:
        if not self.handles_tool_call(message):
            return None
        params = message["params"]
        action = self._tool_action(params)
        self.diagnostics.emit(
            "tool_call",
            action=action,
            ownership="unavailable" if params["threadId"] in self.unavailable else "adapter",
        )
        if params["threadId"] in self.unavailable:
            self.diagnostics.emit(
                "tool_call", action=action, ownership="unavailable", success=False
            )
            return {
                "id": message["id"],
                "result": {
                    "success": False,
                    "contentItems": [
                        {
                            "type": "inputText",
                            "text": "Session controls are unavailable for this chat. Check its Codex configuration and file permissions, then start a new chat through ug. Other chats are unchanged.",
                        }
                    ],
                },
            }
        context = self.threads[params["threadId"]]
        try:
            self.check_binding()
            result = await context.router.call(params)
        except (OSError, RuntimeError, ValueError) as exc:
            result = {"success": False, "contentItems": [{"type": "inputText", "text": str(exc)}]}
        self.diagnostics.emit(
            "tool_call", action=action, ownership="adapter", success=result.get("success") is True
        )
        return {"id": message["id"], "result": result}


async def bridge(
    client_input, client_output, upstream_input, upstream_output, controls: DesktopControls
) -> None:
    output_lock = asyncio.Lock()
    upstream_lock = asyncio.Lock()
    tasks: set[asyncio.Task] = set()

    def lines(stream) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def read() -> None:
            try:
                while raw := stream.readline():
                    loop.call_soon_threadsafe(queue.put_nowait, raw)
            except (OSError, RuntimeError, ValueError):
                pass
            finally:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(queue.put_nowait, None)

        # Closing an app-server must not wait for another line from a live GUI stdin.
        threading.Thread(target=read, daemon=True).start()
        return queue

    client_lines, upstream_lines = lines(client_input), lines(upstream_output)

    async def send(stream, lock, message: dict) -> None:
        async with lock:
            await asyncio.to_thread(stream.write, json.dumps(message).encode() + b"\n")
            await asyncio.to_thread(stream.flush)

    async def handle_tool(message: dict) -> None:
        if not controls.handles_tool_call(message):
            await send(client_output, output_lock, message)
            return
        try:
            response = await controls.tool_call(message)
        except Exception as exc:  # noqa: BLE001 -- An owned tool must settle its native request after a handler failure.
            controls.diagnostics.emit(
                "error",
                error_kind="unexpected",
                error_reason=error_reason(exc),
                ownership="adapter",
            )
            response = {
                "id": message["id"],
                "result": {
                    "success": False,
                    "contentItems": [
                        {
                            "type": "inputText",
                            "text": "Smart Router could not finish this command. Run $smart-router status to check this chat's state.",
                        }
                    ],
                },
            }
        if response is None:
            await send(client_output, output_lock, message)
        else:
            await send(upstream_input, upstream_lock, response)

    async def forward_client() -> None:
        while (raw := await client_lines.get()) is not None:
            message = json.loads(raw)
            try:
                await controls.before_client(message)
            except (OSError, RuntimeError, ValueError) as exc:
                controls.diagnostics.emit(
                    "error",
                    error_kind=error_kind(exc),
                    error_reason=error_reason(exc),
                    ownership="unknown",
                )
                await send(
                    client_output,
                    output_lock,
                    {
                        "id": message.get("id"),
                        "error": {"code": -32602, "message": str(exc)},
                    },
                )
                continue
            await send(upstream_input, upstream_lock, message)
        upstream_input.close()

    async def forward_upstream() -> None:
        while (raw := await upstream_lines.get()) is not None:
            message = json.loads(raw)
            await controls.observe(message)
            if message.get("method") == "item/tool/call":
                task = asyncio.create_task(handle_tool(message))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
            else:
                await send(client_output, output_lock, message)

    readers = [asyncio.create_task(forward_client()), asyncio.create_task(forward_upstream())]
    try:
        done, _ = await asyncio.wait(readers, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        if readers[0] in done and readers[1] not in done:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(readers[1], timeout=CLIENT_DRAIN_TIMEOUT_SECONDS)
    finally:
        validation_tasks = list(controls.validation_tasks.values())
        for task in [*readers, *tasks, *validation_tasks]:
            task.cancel()
        await asyncio.gather(*readers, *tasks, *validation_tasks, return_exceptions=True)


def is_session_server(argv: list[str]) -> bool:
    command_index = codex_command_index(argv)
    return bool(
        command_index is not None
        and argv[command_index] == "app-server"
        and not any(
            arg in {"generate-json-schema", "generate-ts", "--help", "-h", "--version", "-V"}
            or arg == "--print-startup-config"
            or arg.startswith(("ws://", "wss://", "unix://"))
            for arg in argv[command_index + 1 :]
        )
    )


def verify_runtime(native_cli: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="ug-codex-capabilities-") as directory:
        try:
            result = subprocess_cross_os.run(
                [
                    str(native_cli),
                    "app-server",
                    "generate-json-schema",
                    "--experimental",
                    "--out",
                    directory,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(
                "Timed out checking Codex Desktop runtime capabilities. "
                "Check the bundled executable path and retry the launch."
            ) from None
        try:
            turn = json.loads((Path(directory) / "v2/TurnStartParams.json").read_bytes())
            thread = json.loads((Path(directory) / "v2/ThreadStartParams.json").read_bytes())
            compatible = (
                result.returncode == 0
                and "responsesapiClientMetadataPatch" in turn["properties"]
                and "dynamicTools" in thread["properties"]
            )
        except (OSError, KeyError, ValueError):
            compatible = False
        if not compatible:
            raise RuntimeError(
                "This bundled Codex runtime lacks native session controls. Update Codex Desktop "
                "to a build supporting turn/start.responsesapiClientMetadataPatch and dynamicTools."
            )


def launch(app: Path, native_cli: Path) -> None:
    if sys.platform not in {"darwin", "win32"}:
        raise RuntimeError(
            "Codex Desktop session controls support native macOS and Windows only; WSL is unsupported."
        )
    suffix = ".exe" if sys.platform == "win32" else ""
    adapter = Path(sysconfig.get_path("scripts")) / f"ug-codex-desktop{suffix}"
    if not adapter.is_file():
        raise RuntimeError(
            "This UG installation has no Desktop adapter. Upgrade or reinstall Unity Gateway."
        )
    if not app.is_file() or not native_cli.is_file() or native_cli.resolve() == adapter.resolve():
        raise RuntimeError(
            "Supply the Desktop app executable and its bundled native Codex executable."
        )
    verify_runtime(native_cli)
    cli_path = adapter
    try:
        state = codex_routing._desktop_state()
        policy = managed_config.load_managed_state(workspace.state_workspace_key(state)) or {}
        _, _, managed = codex_routing._configuration(state, policy)
        codex_routing.configure_session_hook(state, managed=managed, native_cli=native_cli)
        install_skill(SMART_ROUTER_SKILL, "codex", config_io.APP_DIR.parent)
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        print_warning_err(
            f"Codex Desktop session controls are unavailable ({exc}); starting Desktop natively."
        )
        cli_path = native_cli
    launcher.spawn_detached(
        [str(app.absolute())],
        env={
            **os.environ,
            "CODEX_CLI_PATH": str(cli_path.absolute()),
            NATIVE_CLI_ENV: str(native_cli.absolute()),
        },
    )


def main() -> None:
    argv = sys.argv[1:]
    diagnostics = AdapterDiagnostics()
    diagnostics.emit("entry", **argument_shape(argv))
    session_server = is_session_server(argv)
    diagnostics.emit("dispatch", mode="session" if session_server else "passthrough")
    tls.apply()
    native = os.environ.get(NATIVE_CLI_ENV)
    if not native or not Path(native).is_absolute() or not Path(native).is_file():
        raise SystemExit(
            "Desktop native runtime is unavailable. Quit Desktop and launch with ug chatgpt-desktop."
        )
    if not session_server:
        launcher.exec_or_spawn([native, *argv])
        return
    try:
        state = codex_routing._desktop_state()
        if state.get("workspace_id"):
            workspace.pin(state["workspace"], state["workspace_id"])
        policy = managed_config.load_managed_state(workspace.state_workspace_key(state)) or {}
        settings, models, _ = codex_routing._configuration(state, policy)
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        diagnostics.emit(
            "error", error_kind=error_kind(exc), error_reason=error_reason(exc), ownership="unknown"
        )
        print_warning_err(
            f"Desktop session controls could not start ({exc}); starting the native Codex runtime."
        )
        launcher.exec_or_spawn([native, *argv])
        return
    with tempfile.TemporaryDirectory(prefix="ug-codex-desktop-") as directory:
        root = Path(directory)
        controller = DesktopControls(root, state, policy, settings, models, diagnostics=diagnostics)
        env = {**controller.environment, SESSION_ROOT_ENV: directory}
        env.pop(session_env.SESSION_ENV_VAR, None)
        env.pop(session_env.SESSION_PYTHON_ENV_VAR, None)
        process = subprocess_cross_os.popen(
            [native, *argv], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env
        )
        try:
            asyncio.run(
                bridge(
                    sys.stdin.buffer, sys.stdout.buffer, process.stdin, process.stdout, controller
                )
            )
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        raise SystemExit(process.returncode)


if __name__ == "__main__":
    main()
