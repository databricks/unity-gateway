"""Thread-bound controls on Desktop's existing native app-server stdio connection."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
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
from ucode.constants import ENABLE_SUBAGENT_ROUTING_ENV_VAR, SMART_ROUTING_CONFIG_KEYS
from ucode.custom_oauth import state_cli_profile
from ucode.os_compatibility import subprocess_cross_os
from ucode.skills import SMART_ROUTER_SKILL, install_skill
from ucode.smart_routing import codex_routing as routing_client
from ucode.smart_routing import config, routing, session_env
from ucode.smart_routing.codex_metadata import RoutingMetadata
from ucode.smart_routing.codex_smart_router import CodexSmartRouter, ThreadOwnership
from ucode.smart_routing.prompt_route import router_hook_token_with_deadline

NATIVE_CLI_ENV = "UG_CODEX_DESKTOP_NATIVE_CLI"
SESSION_ROOT_ENV = "UG_CODEX_DESKTOP_SESSION_ROOT"
_ATTRIBUTION_KEYS = frozenset({"smart_router_state", "smart_router_recipe_name"})
_THREAD_METHODS = frozenset({"thread/start", "thread/resume", "thread/fork"})


def thread_controls(root: Path, thread_id: object) -> Path:
    if not isinstance(thread_id, str):
        raise ValueError("Desktop did not supply a valid thread ID; start a new chat.")
    try:
        canonical = str(UUID(thread_id))
    except (ValueError, AttributeError) as exc:
        raise ValueError("Desktop did not supply a valid thread ID; start a new chat.") from exc
    if canonical != thread_id:
        raise ValueError("Desktop did not supply a canonical thread ID; start a new chat.")
    return root / canonical / "env.json"


def controls_for_thread(root: Path, thread_id: object) -> Path:
    controls = thread_controls(root, thread_id)
    binding = controls.with_name("root.json")
    if binding.exists():
        controls = thread_controls(root, json.loads(binding.read_bytes())["root"])
    if not controls.is_file():
        raise ValueError("Desktop session context is unavailable; start a new chat through ug.")
    return controls


def is_bound_child(thread_id: str) -> bool:
    root = os.environ.get(SESSION_ROOT_ENV)
    return bool(root and thread_controls(Path(root), thread_id).with_name("root.json").is_file())


def _check_cwd(cwd: object) -> Path:
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        raise ValueError("Desktop did not identify this chat's workspace; reopen the workspace.")
    path = Path(cwd).resolve()
    home = codex_routing._home()
    if any(
        (parent / ".codex" / "config.toml").exists()
        for parent in (path, *path.parents)
        if parent / ".codex" != home
    ):
        raise ValueError(
            "Desktop session controls cannot verify project Codex provider overrides. "
            "Use a workspace without .codex/config.toml or launch through ug codex."
        )
    return path


@dataclass
class _Thread:
    router: CodexSmartRouter
    metadata: RoutingMetadata
    cwd: Path


class DesktopControls:
    def __init__(self, root: Path, state: dict, policy: dict, settings: dict, models: list[str]):
        self.root = root
        self.state = state
        self.policy = policy
        self.settings = settings
        self.models = models
        self.threads: dict[str, _Thread] = {}
        self.children: dict[str, str] = {}
        self.unavailable: set[str] = set()
        self.foreign: set[str] = set()
        self.pending: dict[str | int, tuple[dict, Path, CodexSmartRouter]] = {}
        self.environment = dict(os.environ)
        self.revision = config.selected_version(self.environment)
        config.apply_config(self.environment, agent="codex")
        self.environment[ENABLE_SUBAGENT_ROUTING_ENV_VAR] = "1"
        self.recipe = routing.configured_router_name()

    def check_binding(self) -> None:
        state = codex_routing._desktop_state()
        policy = managed_config.load_managed_state(workspace.state_workspace_key(state)) or {}
        if state != self.state or policy != self.policy:
            raise ValueError("The configured workspace changed. Quit Desktop and relaunch with ug.")
        current, _, _ = codex_routing._configuration(state, policy, resolved_models=self.models)
        if current != self.settings:
            raise ValueError("Codex settings changed. Quit Desktop and relaunch with ug.")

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
        if not isinstance(params, dict):
            return
        if method == "initialize":
            capabilities = params.setdefault("capabilities", {})
            if isinstance(capabilities, dict):
                capabilities["experimentalApi"] = True
            return
        request_id = message.get("id")
        if method in _THREAD_METHODS and isinstance(request_id, (str, int)):
            source_thread = params.get("threadId")
            if source_thread in self.foreign:
                return
            tools = params.get("dynamicTools")
            if isinstance(tools, list) and any(
                isinstance(tool, dict) and tool.get("name") == "ug_smart_router" for tool in tools
            ):
                self.pending[request_id] = (message, Path.cwd(), self._router(self.root / "unused"))
                self.pending[request_id][2].before_tui(message)
                return
            if method != "thread/start" and source_thread not in self.threads:
                raise ValueError(
                    "This chat was not started by the current Desktop integration. "
                    "Start a new chat through ug; no routing settings changed."
                )
            self.check_binding()
            if "smart_router_state" in self.settings.get("responses_api_metadata", {}):
                raise ValueError(
                    "A static responses_api_metadata.smart_router_state overrides session attribution. "
                    "Remove that static setting, then relaunch Desktop through ug."
                )
            configured_recipe = self.settings.get("responses_api_metadata", {}).get(
                "smart_router_recipe_name"
            )
            if configured_recipe and configured_recipe != self.recipe:
                raise ValueError(
                    "Static smart_router_recipe_name conflicts with this launch's recipe. "
                    "Remove that static setting, then relaunch Desktop through ug."
                )
            native_cwd = params.get("cwd")
            if native_cwd is None and source_thread in self.threads:
                native_cwd = str(self.threads[source_thread].cwd)
            cwd = _check_cwd(native_cwd)
            if params.get("modelProvider") not in (None, "Databricks"):
                raise ValueError(
                    "Desktop session controls require the configured Databricks provider."
                )
            overrides = params.get("config") or {}
            if not isinstance(overrides, dict) or any(
                key in {"profile", "hooks"}
                or key.startswith(("model_provider", "profiles.", "hooks."))
                for key in overrides
            ):
                raise ValueError(
                    "Desktop session controls cannot verify provider or hook overrides."
                )
            metadata = self.settings.get("responses_api_metadata", {})
            extra_metadata = overrides.get("responses_api_metadata", {})
            if not isinstance(metadata, dict) or not isinstance(extra_metadata, dict):
                raise ValueError("Desktop session attribution requires a metadata object.")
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
                "features.multi_agent_v2.non_code_mode_only": False,
            }
            provisional = self.root / f"pending-{uuid4().hex}"
            provisional.mkdir()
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
            self.pending[request_id] = (message, cwd, router)
            return
        if method not in ("turn/start", "turn/steer"):
            return
        thread_id = params.get("threadId")
        if thread_id in self.foreign:
            return
        context = self.threads.get(thread_id) if isinstance(thread_id, str) else None
        if context is None:
            raise ValueError(
                "Desktop session context is unavailable. Quit Desktop, launch with "
                "ug chatgpt-desktop and start a new chat. No routing settings changed."
            )
        self.check_binding()
        if params.get("cwd") is not None and _check_cwd(params["cwd"]) != context.cwd:
            raise ValueError("This chat's workspace changed; start a new chat in that workspace.")
        if params.get("modelProvider") not in (None, "Databricks"):
            raise ValueError("Desktop session controls require the configured Databricks provider.")
        context.router.before_tui(message)
        await context.metadata.before_tui(message)
        if method == "turn/start":
            texts = [
                item.get("text", "") for item in params.get("input", []) if isinstance(item, dict)
            ]
            session_env.write_latest_user_instruction(context.router.controls, "\n".join(texts))

    async def observe(self, message: dict) -> None:
        params = message.get("params")
        if message.get("method") == "thread/started" and isinstance(params, dict):
            thread = params.get("thread")
            if isinstance(thread, dict):
                source = thread.get("source")
                subagent = source.get("subAgent") if isinstance(source, dict) else None
                spawned = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
                parent = thread.get("parentThreadId") or (
                    spawned.get("parent_thread_id") if isinstance(spawned, dict) else None
                )
                root_id = parent if parent in self.threads else self.children.get(parent)
                if root_id is not None and isinstance(thread.get("id"), str):
                    controls = thread_controls(self.root, thread["id"])
                    config_io.atomic_write_json(controls.with_name("root.json"), {"root": root_id})
                    self.children[thread["id"]] = root_id
        request_id = message.get("id")
        if message.get("method") is None and request_id in self.pending:
            request, cwd, router = self.pending.pop(request_id)
            router.observe(message)
            for thread_id, ownership in router.threads.items():
                if ownership is ThreadOwnership.CALLER:
                    self.foreign.add(thread_id)
                    continue
                if ownership is not ThreadOwnership.ROOT:
                    continue
                result = message.get("result", {})
                try:
                    native_cwd = _check_cwd(result.get("cwd"))
                except ValueError:
                    native_cwd = None
                if result.get("modelProvider") != "Databricks" or native_cwd != cwd:
                    self.unavailable.add(thread_id)
                    continue
                controls = thread_controls(self.root, thread_id)
                controls.parent.mkdir(exist_ok=True)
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
                if fresh and session_env.session_routing_enabled(controls):
                    verdict = await asyncio.to_thread(router.check_model_list, thread_id)
                    if verdict["routing_disabled"]:
                        session_env.disable_session_routing(env=router.environment)
                metadata = RoutingMetadata(controls, lambda _: None)
                self.threads[thread_id] = _Thread(router, metadata, cwd)
            return
        for context in self.threads.values():
            context.router.observe(message)
            context.metadata.observe(message)

    async def tool_call(self, message: dict) -> dict | None:
        params = message.get("params")
        if not isinstance(params, dict):
            return None
        context = self.threads.get(params.get("threadId"))
        if params.get("threadId") in self.unavailable and params.get("tool") == "ug_smart_router":
            return {
                "id": message["id"],
                "result": {
                    "success": False,
                    "contentItems": [
                        {
                            "type": "inputText",
                            "text": "Desktop could not verify this chat's Databricks provider and workspace. Start a new chat through ug after checking Codex configuration. No routing settings changed.",
                        }
                    ],
                },
            }
        if context is None or not context.router.handles(message):
            return None
        try:
            self.check_binding()
            result = await context.router.call(params)
        except (OSError, RuntimeError, ValueError) as exc:
            result = {"success": False, "contentItems": [{"type": "inputText", "text": str(exc)}]}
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
        response = await controls.tool_call(message)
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
            await asyncio.wait_for(readers[1], timeout=5)
    finally:
        for task in [*readers, *tasks]:
            task.cancel()
        await asyncio.gather(*readers, *tasks, return_exceptions=True)


def is_session_server(argv: list[str]) -> bool:
    return bool(
        argv
        and argv[0] == "app-server"
        and not any(
            arg in {"generate-json-schema", "generate-ts", "--help", "-h", "--version", "-V"}
            or arg == "--print-startup-config"
            or arg.startswith(("ws://", "wss://", "unix://"))
            for arg in argv[1:]
        )
    )


def verify_runtime(native_cli: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="ug-codex-capabilities-") as directory:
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
    state = codex_routing._desktop_state()
    policy = managed_config.load_managed_state(workspace.state_workspace_key(state)) or {}
    _, _, managed = codex_routing._configuration(state, policy)
    codex_routing.configure_session_hook(state, managed=managed)
    install_skill(SMART_ROUTER_SKILL, "codex", config_io.APP_DIR.parent)
    overrides = {
        "CODEX_CLI_PATH": str(adapter.absolute()),
        NATIVE_CLI_ENV: str(native_cli.absolute()),
    }
    previous = {key: os.environ.get(key) for key in overrides}
    try:
        os.environ.update(overrides)
        launcher.exec_or_spawn([str(app.absolute())])
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def main() -> None:
    tls.apply()
    native = os.environ.get(NATIVE_CLI_ENV)
    if not native or not Path(native).is_absolute() or not Path(native).is_file():
        raise SystemExit(
            "Desktop native runtime is unavailable. Quit Desktop and launch with ug chatgpt-desktop."
        )
    argv = sys.argv[1:]
    if not is_session_server(argv):
        launcher.exec_or_spawn([native, *argv])
        return
    state = codex_routing._desktop_state()
    if state.get("workspace_id"):
        workspace.pin(state["workspace"], state["workspace_id"])
    policy = managed_config.load_managed_state(workspace.state_workspace_key(state)) or {}
    settings, models, _ = codex_routing._configuration(state, policy)
    with tempfile.TemporaryDirectory(prefix="ug-codex-desktop-") as directory:
        root = Path(directory)
        controller = DesktopControls(root, state, policy, settings, models)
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
