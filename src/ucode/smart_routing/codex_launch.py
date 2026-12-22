"""Native launch options carried over the session's app-server connection."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ucode.codex_config import CODEX_VALUE_OPTIONS, codex_config_args
from ucode.constants import AGENT_CODEX


@dataclass
class CodexLaunch:
    tui_args: list[str] = field(default_factory=list)
    server_args: list[str] = field(default_factory=list)
    server_switches: list[str] = field(default_factory=list)
    additional_dirs: list[str] = field(default_factory=list)
    permission_params: dict[str, Any] = field(default_factory=dict)
    permission_config: dict[str, Any] = field(default_factory=dict)
    initial_cwd: str | None = field(default=None, init=False)

    def set_permission_config(self, key: str, value: Any) -> None:
        for parent in self.permission_config:
            if key.startswith(parent + "."):
                target = self.permission_config[parent]
                if not isinstance(target, dict):
                    target = self.permission_config[parent] = {}
                names = key[len(parent) + 1 :].split(".")
                for name in names[:-1]:
                    if not isinstance(target.get(name), dict):
                        target[name] = {}
                    target = target[name]
                target[names[-1]] = value
                return
        self.permission_config = {
            name: existing
            for name, existing in self.permission_config.items()
            if not name.startswith(key + ".")
        }
        self.permission_config[key] = value

    @classmethod
    def parse(cls, args: list[str]) -> CodexLaunch:
        from ucode.cloud import native_session_requested

        launch = cls()
        session = native_session_requested(AGENT_CODEX, args)
        explicit = {}
        preset = {}
        bypass = False
        index = 0
        while index < len(args):
            arg = args[index]
            if arg == "--":
                launch.tui_args.extend(args[index:])
                break
            index += 1
            option, equals, value = arg.partition("=")
            attached = not arg.startswith("--") and len(arg) > 2 and arg[:2] in CODEX_VALUE_OPTIONS
            if attached:
                option, value = arg[:2], arg[2:].removeprefix("=")
            tokens = [arg]
            if option in CODEX_VALUE_OPTIONS and not equals and not attached:
                if index == len(args) or (
                    args[index].startswith("-") and option not in {"-c", "--config"}
                ):
                    launch.tui_args.extend(tokens)
                    continue
                value = args[index]
                index += 1
                tokens.append(value)
            if option == "--dangerously-bypass-hook-trust":
                launch.server_switches.append(arg)
            if option in {"--enable", "--disable", "--strict-config"}:
                launch.server_args.extend(tokens)
            if option == "--no-daemon":
                continue  # UG owns a fresh app-server process and reaps it on exit.
            if option == "--add-dir":
                launch.additional_dirs.append(value)
                continue
            if option in {"--config", "-c"}:
                key, assigned, raw = value.partition("=")
                key = key.strip()
                if key != "profile":
                    launch.server_args.extend(tokens)
                if assigned:
                    try:
                        parsed = tomllib.loads(f"value = {raw}")["value"]
                    except tomllib.TOMLDecodeError:
                        parsed = raw.strip()
                    if key in {
                        "sandbox_mode",
                        "approval_policy",
                        "approvals_reviewer",
                        "default_permissions",
                    } or key.startswith(
                        ("approval_policy.", "permissions.", "sandbox_workspace_write")
                    ):
                        launch.set_permission_config(key, parsed)
                        if session:
                            continue
                    if key == "sandbox_workspace_write.writable_roots" or (
                        key == "sandbox_workspace_write"
                        and isinstance(parsed, dict)
                        and "writable_roots" in parsed
                    ):
                        continue  # Native remote clients require these roots on the server.
            if option in {"--sandbox", "-s"}:
                explicit["sandbox"] = value
            elif option in {"--ask-for-approval", "-a"}:
                explicit["approvalPolicy"] = value
            elif option in {"--approve-for-me", "--not-so-yolo"}:
                preset = {
                    "sandbox": "workspace-write",
                    "approvalPolicy": "on-request",
                    "approvalsReviewer": "auto_review",
                }
            elif option == "--full-auto":
                preset = {"sandbox": "workspace-write", "approvalPolicy": "on-request"}
            elif option in {"--dangerously-bypass-approvals-and-sandbox", "--yolo"}:
                bypass = True
            if session and option in {
                "--sandbox",
                "-s",
                "--ask-for-approval",
                "-a",
                "--approve-for-me",
                "--not-so-yolo",
                "--full-auto",
                "--dangerously-bypass-approvals-and-sandbox",
                "--yolo",
            }:
                continue
            launch.tui_args.extend(tokens)
        keys = {
            "sandbox_mode": "sandbox",
            "approval_policy": "approvalPolicy",
            "approvals_reviewer": "approvalsReviewer",
            "default_permissions": "permissions",
        }
        launch.permission_params = {
            keys[key]: value for key, value in launch.permission_config.items() if key in keys
        }
        launch.permission_params.update(preset)
        launch.permission_params.update(explicit)
        if bypass:
            launch.permission_params.update(sandbox="danger-full-access", approvalPolicy="never")
        if "sandbox" in launch.permission_params:
            launch.permission_params.pop("permissions", None)
        native_keys = {value: key for key, value in keys.items()}
        launch.server_args.extend(
            codex_config_args(
                {native_keys[key]: value for key, value in launch.permission_params.items()}
            )
        )
        return launch

    async def before_tui(
        self, message: dict, request: Callable[[str, dict], Awaitable[dict]]
    ) -> None:
        method, params = message.get("method"), message.get("params")
        if method not in {"thread/start", "thread/resume", "thread/fork"} or not isinstance(
            params, dict
        ):
            return
        cwd = params.get("cwd") or os.getcwd()
        if self.initial_cwd is not None:
            # Later resumes and forks own their roots and permission choices.
            if (
                method != "thread/start"
                or not self.additional_dirs
                or cwd != self.initial_cwd
                or params.get("runtimeWorkspaceRoots") is not None
            ):
                return
        elif method != "thread/start":
            if self.permission_config:
                params["config"] = {**(params.get("config") or {}), **self.permission_config}
            params.update(self.permission_params)
            if "sandbox" in self.permission_params:
                params.pop("permissions", None)
        if not self.additional_dirs:
            self.initial_cwd = cwd
            return
        effective = (await request("config/read", {"cwd": cwd, "includeLayers": False})).get(
            "config", {}
        )
        roots = [cwd]
        named = params.get("permissions") or effective.get("default_permissions")
        if not named or "sandbox" in params:
            roots.extend((effective.get("sandbox_workspace_write") or {}).get("writable_roots", []))
        roots.extend(self.additional_dirs)
        params["runtimeWorkspaceRoots"] = list(
            dict.fromkeys(os.path.abspath(os.path.join(cwd, root)) for root in roots)
        )
        self.initial_cwd = cwd
