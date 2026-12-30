"""Claude launch settings and Windows command-line handling."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ucode import gateway_proxy, launcher
from ucode.agents import LaunchOptions, claude
from ucode.agents.claude_auto import apply_auto_context_windows, auto_variant
from ucode.constants import CLOUD_HEADLESS_AUTO_ENV_VAR
from ucode.databricks import AnthropicModelCatalog
from ucode.managed_files import OS

PINNED_MODEL = "global.anthropic.claude-haiku-4-5-20251001-v1:0"


def test_auto_window_respects_limits_and_native_settings(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(claude, "native_settings_paths", lambda **kwargs: (path,))
    models = ["small", "large", "managed", "unlisted-limit"]
    rows = [{"model": model, "autoModel": auto_variant({"model": model})} for model in models]
    catalog = AnthropicModelCatalog(
        models, {}, model_id_to_limits={"small": (32_000, 4096), "large": (2_000_000, 8192)}
    )
    managed = {"modelSettings": {"managed": {"autoCompactWindow": 175_000}}}
    settings = {}
    apply_auto_context_windows(settings, managed, rows, catalog)
    assert settings == {
        "modelSettings": {
            rows[1]["autoModel"]: {"autoCompactWindow": 1_000_000},
            rows[2]["autoModel"]: {"autoCompactWindow": 175_000},
            rows[3]["autoModel"]: {"autoCompactWindow": 200_000},
        }
    }

    for contents in ('{"autoCompactWindow": 150000}', "invalid JSON"):
        path.write_text(contents)
        settings = {}
        apply_auto_context_windows(settings, managed, rows, catalog)
        assert settings == {}


@pytest.fixture
def large_settings(tmp_path, monkeypatch):
    path = tmp_path / "saved settings.json"
    settings = {
        "availableModels": [f"catalog.schema.claude-model-{i:04d}-{'x' * 32}" for i in range(650)],
        "env": {"USER_SETTING": "preserve me"},
        "permissions": {"deny": ["Read(private/**)"]},
    }
    path.write_text(json.dumps(settings), encoding="utf-8")
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", path)
    monkeypatch.setattr(claude, "current_os", lambda: OS.WINDOWS)
    monkeypatch.setattr(launcher, "os", SimpleNamespace(name="nt", environ={}, fstat=os.fstat))
    monkeypatch.setattr(
        claude.shutil, "which", lambda name: str(tmp_path / "Claude Code" / "claude.exe")
    )
    return path, settings


@pytest.mark.parametrize("outcome", [0, 7, "interrupt", "spawn-error"])
def test_windows_pinned_model_spills_settings_until_process_exits(
    large_settings, monkeypatch, outcome
):
    saved_path, original = large_settings
    saved_bytes = saved_path.read_bytes()
    seen = []
    signals = []
    prompt = 'Read "résumé.txt" & keep | %PATH% literal'

    class Process:
        waits = 0

        def wait(self):
            assert seen[0].exists()
            self.waits += 1
            if outcome == "interrupt" and self.waits == 1:
                raise KeyboardInterrupt
            return 7 if outcome == "interrupt" else outcome

        def send_signal(self, value):
            signals.append(value)

    def popen(argv, **kwargs):
        if len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2 >= 32767:
            raise OSError("[WinError 206] The filename or extension is too long")
        settings_path = Path(argv[argv.index("--settings") + 1])
        seen.append(settings_path)
        assert settings_path != saved_path
        merged = json.loads(settings_path.read_text(encoding="utf-8"))
        assert merged == {**original, "env": {**original["env"], "ANTHROPIC_MODEL": PINNED_MODEL}}
        assert argv[-2:] == ["--print", prompt]
        assert argv.count("--settings") == 1
        if outcome == "spawn-error":
            raise OSError("could not start Claude")
        return Process()

    monkeypatch.setattr(claude.subprocess_cross_os, "popen", popen)
    error_type = OSError if outcome == "spawn-error" else SystemExit
    with pytest.raises(error_type) as exc:
        claude.launch(
            {}, ["--print", prompt], options=LaunchOptions(user_pinned_model=PINNED_MODEL)
        )
    if outcome == "spawn-error":
        assert "could not start Claude" in str(exc.value)
    else:
        assert exc.value.code == (7 if outcome == "interrupt" else outcome)
    # The console already sent Ctrl+C to Claude, and Windows send_signal has no SIGINT.
    assert signals == []
    assert len(seen) == 1
    assert not seen[0].parent.exists()
    assert saved_path.read_bytes() == saved_bytes


@pytest.mark.parametrize("spawn_failure", [False, True])
def test_windows_relayed_settings_and_proxy_are_cleaned_up(
    large_settings, monkeypatch, spawn_failure
):
    saved_path, original = large_settings
    saved_bytes = saved_path.read_bytes()
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    server = SimpleNamespace(
        server_address=("127.0.0.1", 12345),
        serve_forever=lambda: None,
        shutdown=Mock(),
        server_close=Mock(),
    )
    cache = SimpleNamespace(stop=Mock())
    client = SimpleNamespace(close=Mock())
    monkeypatch.setattr(claude, "_ensure_subscription_login", lambda: None)
    monkeypatch.setattr(
        gateway_proxy, "start_relay_proxy", lambda *args, **_kwargs: (server, cache, client)
    )
    seen = []
    caller = {
        "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo caller"}]}]}
    }

    def popen(argv, **kwargs):
        settings_path = Path(argv[argv.index("--settings") + 1])
        seen.append(settings_path)
        merged = json.loads(settings_path.read_text(encoding="utf-8"))
        assert merged == {
            **original,
            "apiKeyHelper": "",
            "env": {
                **original["env"],
                **dict.fromkeys(claude.CLAUDE_BLANKED_ENV_KEYS, ""),
                "CLAUDE_CODE_OAUTH_TOKEN": "",
            },
            **caller,
        }
        assert "--setting-sources" not in argv
        if spawn_failure:
            raise OSError("could not start Claude")

        def wait():
            assert settings_path.exists()
            return 3

        return SimpleNamespace(wait=wait)

    monkeypatch.setattr(claude.subprocess_cross_os, "popen", popen)
    with pytest.raises(OSError if spawn_failure else SystemExit) as exc:
        claude.launch(
            {
                "workspace": "https://example.databricks.com",
                "claude_relayed": True,
                "relayed_proxy_port": 12345,
            },
            ["--settings", json.dumps(caller), "--print", "hello"],
            options=LaunchOptions(),
        )
    if not spawn_failure:
        assert exc.value.code == 3
    assert len(seen) == 1
    assert not seen[0].parent.exists()
    cache.stop.assert_called_once()
    server.shutdown.assert_called_once()
    server.server_close.assert_called_once()
    client.close.assert_called_once()
    assert saved_path.read_bytes() == saved_bytes


@pytest.mark.parametrize("payload_kind", ["large-catalog", "unicode-prompt"])
def test_spilled_settings_are_readable_by_a_real_child(large_settings, payload_kind):
    saved_path, original = large_settings
    prompt = 'Read "résumé.txt" & keep | %PATH% literal'
    if payload_kind == "unicode-prompt":
        original = {"env": {"USER_SETTING": "p" * 18_000}}
        saved_path.write_text(json.dumps(original), encoding="utf-8")
        prompt = "😀" * 8_000
    child = (
        "import json, pathlib, sys; "
        "settings = json.loads(pathlib.Path(sys.argv[sys.argv.index('--settings') + 1]).read_text(encoding='utf-8')); "
        "assert settings['env']['ANTHROPIC_MODEL'] == sys.argv[-3]; "
        "assert settings['env']['USER_SETTING']; "
        "print(len(settings.get('availableModels', [])), len(sys.argv[-1]))"
    )
    with claude._claude_launch_argv(
        sys.executable,
        ["--model", PINNED_MODEL, "--print", prompt],
        settings_override={"env": {"ANTHROPIC_MODEL": PINNED_MODEL}},
    ) as (argv, _):
        settings_path = Path(argv[argv.index("--settings") + 1])
        assert settings_path.is_file() and settings_path != saved_path
        result = subprocess.run(
            [sys.executable, "-c", child, *argv[1:]],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
        assert result.stdout.strip() == f"{len(original.get('availableModels', []))} {len(prompt)}"
    assert not settings_path.parent.exists()


def test_simultaneous_launches_keep_separate_settings(large_settings):
    saved_path, _ = large_settings
    saved_bytes = saved_path.read_bytes()
    with claude._claude_launch_argv(
        "claude", [], settings_override={"env": {"ANTHROPIC_MODEL": "first-model"}}
    ) as (first, _):
        first_path = Path(first[first.index("--settings") + 1])
        with claude._claude_launch_argv(
            "claude", [], settings_override={"env": {"ANTHROPIC_MODEL": "second-model"}}
        ) as (second, _):
            second_path = Path(second[second.index("--settings") + 1])
            assert first_path != second_path
            assert (
                json.loads(first_path.read_text(encoding="utf-8"))["env"]["ANTHROPIC_MODEL"]
                == "first-model"
            )
            assert (
                json.loads(second_path.read_text(encoding="utf-8"))["env"]["ANTHROPIC_MODEL"]
                == "second-model"
            )
        assert first_path.is_file()
        assert not second_path.parent.exists()
    assert not first_path.parent.exists()
    assert saved_path.read_bytes() == saved_bytes


@pytest.mark.parametrize("platform", [OS.LINUX, OS.MACOS])
def test_posix_launch_keeps_inline_settings(large_settings, monkeypatch, platform):
    _, original = large_settings
    monkeypatch.setattr(claude, "current_os", lambda: platform)
    with claude._claude_launch_argv("claude", ["--settings", "{}", "--print", "hello"]) as (
        argv,
        _,
    ):
        assert json.loads(argv[argv.index("--settings") + 1]) == original
        assert argv[-2:] == ["--print", "hello"]


@pytest.mark.parametrize("platform", [OS.LINUX, OS.MACOS, OS.WINDOWS])
def test_relayed_inline_settings_are_private_and_cleaned_up(large_settings, monkeypatch, platform):
    saved_path, _ = large_settings
    saved_path.write_text(json.dumps({"env": {"UNRELATED_SECRET": "saved-secret"}}))
    monkeypatch.setattr(claude, "current_os", lambda: platform)
    caller = {"hooks": {"SessionStart": [{"hooks": [{"type": "command"}]}]}}
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "private-oauth-token")

    with claude._claude_launch_argv("claude", ["--settings", json.dumps(caller)], relayed=True) as (
        argv,
        _,
    ):
        settings_path = Path(argv[argv.index("--settings") + 1])
        assert all(
            "saved-secret" not in argument and "private-oauth-token" not in argument
            for argument in argv
        )
        assert not argv[argv.index("--settings") + 1].startswith("{")
        if sys.platform != "win32":
            assert settings_path.stat().st_mode & 0o777 == 0o600
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        assert settings["env"]["UNRELATED_SECRET"] == "saved-secret"
        assert settings["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "private-oauth-token"
        assert settings["hooks"] == caller["hooks"]
    assert not settings_path.parent.exists()


def test_short_windows_launch_keeps_inline_settings(large_settings):
    saved_path, _ = large_settings
    saved_path.write_text('{"env":{"USER_SETTING":"keep"}}', encoding="utf-8")
    with claude._claude_launch_argv(
        "claude", [], settings_override={"env": {"ANTHROPIC_MODEL": PINNED_MODEL}}
    ) as (argv, _):
        assert json.loads(argv[argv.index("--settings") + 1]) == {
            "env": {"USER_SETTING": "keep", "ANTHROPIC_MODEL": PINNED_MODEL}
        }


def _launch_for_sandbox(
    monkeypatch,
    tmp_path,
    tool_args,
    *,
    requested=True,
    user_settings=None,
    ucode_settings=None,
):
    """Launch Claude as a headless Sandbox run would, and report the argv and env it execs with."""
    ucode_path = tmp_path / "ucode-settings.json"
    user_path = tmp_path / "user-settings.json"
    if ucode_settings is not None:
        ucode_path.write_text(json.dumps(ucode_settings), encoding="utf-8")
    if user_settings is not None:
        user_path.write_text(json.dumps(user_settings), encoding="utf-8")
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", ucode_path)
    monkeypatch.setattr(claude, "native_settings_paths", lambda **kwargs: (user_path,))
    monkeypatch.setattr(claude, "ensure_hooks_modules_gate", lambda: None)
    monkeypatch.setattr(claude, "_resolve_launch_binary", lambda _binary: "native-claude")
    monkeypatch.setattr(claude, "use_server_side_web_search", lambda _state: False)
    monkeypatch.setattr(claude, "_external_web_search_args", lambda _state, args: args)
    if requested:
        monkeypatch.setenv(CLOUD_HEADLESS_AUTO_ENV_VAR, "1")
    else:
        monkeypatch.delenv(CLOUD_HEADLESS_AUTO_ENV_VAR, raising=False)
    seen: dict = {}

    def capture(argv):
        seen["argv"] = list(argv)
        seen["env_has_request"] = CLOUD_HEADLESS_AUTO_ENV_VAR in os.environ

    monkeypatch.setattr(claude, "exec_or_spawn", capture)
    claude.launch({}, tool_args, options=LaunchOptions())
    return seen


def test_headless_sandbox_claude_defaults_to_auto_permission_mode(monkeypatch, tmp_path):
    seen = _launch_for_sandbox(monkeypatch, tmp_path, ["-p", "fix the parser"])
    argv = seen["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "auto"
    assert argv[-2:] == ["-p", "fix the parser"]


@pytest.mark.parametrize(
    "caller_flags",
    [
        ["--permission-mode", "plan"],
        ["--permission-mode=acceptEdits"],
        ["--dangerously-skip-permissions"],
    ],
)
def test_headless_sandbox_claude_keeps_a_permission_mode_the_caller_chose(
    monkeypatch, tmp_path, caller_flags
):
    seen = _launch_for_sandbox(monkeypatch, tmp_path, [*caller_flags, "-p", "task"])
    assert "auto" not in seen["argv"]
    assert all(flag in seen["argv"] for flag in caller_flags)


def test_headless_sandbox_claude_allow_bypass_still_defaults_to_auto(monkeypatch, tmp_path):
    caller_args = ["--allow-dangerously-skip-permissions", "-p", "task"]
    seen = _launch_for_sandbox(monkeypatch, tmp_path, caller_args)
    argv = seen["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "auto"
    assert argv[-len(caller_args) :] == caller_args


@pytest.mark.parametrize("source", ["ucode", "user", "caller"])
def test_headless_sandbox_claude_keeps_a_default_mode_set_by_settings(
    monkeypatch, tmp_path, source
):
    mode = {"permissions": {"defaultMode": "acceptEdits"}}
    settings = {"ucode_settings": None, "user_settings": None}
    tool_args = ["-p", "task"]
    if source == "caller":
        tool_args = ["--settings", json.dumps(mode), *tool_args]
    else:
        settings[f"{source}_settings"] = mode
    seen = _launch_for_sandbox(monkeypatch, tmp_path, tool_args, **settings)
    assert "auto" not in seen["argv"]


@pytest.mark.parametrize("filename", ["user-settings.json", "ucode-settings.json"])
def test_headless_sandbox_claude_preserves_bom_permission_settings(monkeypatch, tmp_path, filename):
    path = tmp_path / filename
    path.write_text(json.dumps({"permissions": {"defaultMode": "plan"}}), encoding="utf-8-sig")
    original = path.read_bytes()
    seen = _launch_for_sandbox(monkeypatch, tmp_path, ["-p", "task"])
    assert "--permission-mode" not in seen["argv"]
    assert path.read_bytes() == original


@pytest.mark.parametrize("contents", ["invalid JSON", "[]", "directory", "invalid-utf8"])
def test_headless_sandbox_claude_leaves_unreadable_native_settings_authoritative(
    monkeypatch, tmp_path, contents
):
    path = tmp_path / "user-settings.json"
    if contents == "directory":
        path.mkdir()
    elif contents == "invalid-utf8":
        path.write_bytes(b"\xff")
    else:
        path.write_text(contents, encoding="utf-8")
    seen = _launch_for_sandbox(monkeypatch, tmp_path, ["-p", "task"])
    assert "--permission-mode" not in seen["argv"]


def test_headless_sandbox_claude_ignores_settings_without_a_default_mode(monkeypatch, tmp_path):
    seen = _launch_for_sandbox(
        monkeypatch,
        tmp_path,
        ["-p", "task"],
        ucode_settings={"permissions": {"deny": ["Read(private/**)"]}},
        user_settings={"permissions": {"allow": ["Bash(ls)"]}},
    )
    assert seen["argv"][seen["argv"].index("--permission-mode") + 1] == "auto"


def test_auto_mode_is_not_added_without_the_sandbox_request(monkeypatch, tmp_path):
    seen = _launch_for_sandbox(monkeypatch, tmp_path, ["-p", "task"], requested=False)
    assert "--permission-mode" not in seen["argv"]


def test_auto_mode_request_is_consumed_before_the_agent_starts(monkeypatch, tmp_path):
    seen = _launch_for_sandbox(monkeypatch, tmp_path, ["-p", "task"])
    assert seen["env_has_request"] is False
    assert CLOUD_HEADLESS_AUTO_ENV_VAR not in os.environ
