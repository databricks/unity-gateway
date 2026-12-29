"""Bounded native Claude sessions for component tests (no gateway credentials)."""

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path

from ucode.agents.claude import _enable_header_mod, managed_mod_files
from ucode.constants import AGENT_CLAUDE
from ucode.smart_routing.config import resolve_environment
from ucode.smart_routing.v2 import (
    CLAUDE_ROUTING_PLUGIN_NAME,
    _claude_mod_launch_args,
    _claude_mod_launch_options,
    _write_routed_claude_plugin,
)


def install_header_mod(root: Path) -> Path:
    for path, text in managed_mod_files(root).items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


class Session:
    def __init__(
        self,
        binary,
        root,
        env,
        api="http://127.0.0.1:1",
        route_command=(),
        options=None,
        resume=None,
        hooks=None,
        auto_picker=None,
        user_settings=None,
        launch_settings=None,
        model="claude-sonnet-4-6",
        managed_settings=None,
        extra_body='{"caller_field":"keep"}',
        extra_process_env=None,
        plugin_root=None,
        tools=("Agent",),
        enable_header_mod_in_launch=True,
        enable_elegant_meadow=True,
        config_dir=None,
        debug_file=None,
    ):
        assert not {"env", "pluginConfigs"}.intersection(launch_settings or {}), (
            "Use env and auto_picker to configure the native session fixture"
        )
        self.root = root
        root.mkdir(exist_ok=True)
        config_dir = config_dir or root / "config"
        resume_args = []
        if resume is not None:
            target = root / "resume" / resume.name
            target.parent.mkdir()
            shutil.copyfile(resume, target)
            resume_args = ["--resume", str(target)]
        self.plugin = plugin_root or root / "plugin"
        if plugin_root is None:
            _write_routed_claude_plugin(self.plugin, [])
            shutil.copyfile(
                Path(__file__).with_name("observe.ts"), self.plugin / "hooks/observe.ts"
            )
            (self.plugin / "hooks/hooks.json").write_text('{"modules":["./observe.ts"]}')
        if plugin_root is None:
            skill = config_dir / "skills/smart-router"
            skill.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(
                Path(__file__).parents[2] / "skills/smart-router/SKILL.md", skill / "SKILL.md"
            )
        if user_settings is not None:
            config_dir.mkdir(parents=True, exist_ok=True)
            (config_dir / "settings.json").write_text(json.dumps(user_settings))
        options = {
            **_claude_mod_launch_options(env),
            **(options or {}),
            "routeCommand": list(route_command),
        }
        if auto_picker is not None:
            options["autoPicker"] = json.dumps(auto_picker)
        session_env = resolve_environment(env, agent=AGENT_CLAUDE)
        if extra_body is None:
            session_env.pop("CLAUDE_CODE_EXTRA_BODY", None)
        else:
            session_env.setdefault("CLAUDE_CODE_EXTRA_BODY", extra_body)
        settings = {
            **(launch_settings or {}),
            "env": session_env,
            "pluginConfigs": {CLAUDE_ROUTING_PLUGIN_NAME: {"options": options}},
        }
        if hooks is not None:
            settings["hooks"] = hooks
        header_root = install_header_mod(root / "managed-mod")
        if enable_header_mod_in_launch:
            _enable_header_mod(settings, header_root)
        command_prefix = []
        if managed_settings is not None:
            settings.pop("prependPlugins", None)
            # Give only this process a managed policy; never write the host's /etc settings.
            policy = root / "managed-settings"
            policy.mkdir()
            (policy / "managed-settings.json").write_text(json.dumps(managed_settings))
            command_prefix = [
                "bwrap",
                "--die-with-parent",
                "--unshare-user",
                "--unshare-pid",
                "--bind",
                "/",
                "/",
                "--dev",
                "/dev",
                "--ro-bind",
                str(policy),
                "/etc/claude-code",
                "--",
            ]
        process_env = {
            **{
                key: os.environ[key]
                for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP")
                if key in os.environ
            },
            "HOME": str(root),
            "CLAUDE_CONFIG_DIR": str(config_dir),
            "ANTHROPIC_BASE_URL": api,
            "ANTHROPIC_API_KEY": "fixture-dummy-key",
            "CLAUDE_CODE_MAX_RETRIES": "0",
            **({"CLAUDE_CODE_ELEGANT_MEADOW": "1"} if enable_elegant_meadow else {}),
            "DISABLE_AUTOUPDATER": "1",
        }
        nonessential = env.get(
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1" if managed_settings is None else ""
        )
        if nonessential:
            process_env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = nonessential
        # Add-only: an override could drop fixture essentials like CLAUDE_CODE_MAX_RETRIES.
        overlap = set(extra_process_env or {}).intersection(process_env)
        assert not overlap, f"extra_process_env overlaps fixture keys: {sorted(overlap)}"
        process_env.update(extra_process_env or {})
        self.proc = subprocess.Popen(
            [
                *command_prefix,
                binary,
                "-p",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--verbose",
                *(["--debug-file", str(debug_file)] if debug_file is not None else []),
                *resume_args,
                *_claude_mod_launch_args(options),
                "--setting-sources",
                "user",
                "--settings",
                json.dumps(settings),
                *(["--model", model] if model else []),
                "--tools",
                ",".join(tools),
                # The fixture allows its tools explicitly; auto mode adds classifier requests.
                "--permission-mode",
                "default",
                "--allowedTools",
                ",".join(tools),
                "--plugin-dir",
                str(self.plugin),
            ],
            cwd=root,
            env=process_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.lines = queue.Queue()
        self.errors = []
        self.readers = [
            threading.Thread(
                target=lambda: [self.lines.put(line) for line in self.proc.stdout], daemon=True
            ),
            threading.Thread(target=lambda: self.errors.extend(self.proc.stderr), daemon=True),
        ]
        for reader in self.readers:
            reader.start()

    def send(self, prompt, *, expect_error=False, timeout=30):
        self.proc.stdin.write(
            json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n"
        )
        self.proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            event = json.loads(self.lines.get(timeout=max(0, deadline - time.monotonic())))
            if event.get("type") == "result":
                assert bool(event.get("is_error")) == expect_error, event.get("result")
                return event

    def observe(self):
        result = self.send("/routing-probe")
        assert result["num_turns"] == 0 and result["usage"]["output_tokens"] == 0
        return json.loads(result["result"].partition(": ")[2])

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        for reader in self.readers:
            reader.join(timeout=5)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            stream.close()
