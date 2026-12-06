"""Claude launch settings and Windows command-line handling."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.owners import TestOwner
from ucode import gateway_proxy, launcher
from ucode.agents import LaunchOptions, claude
from ucode.agents.claude_auto import apply_auto_context_windows, auto_variant
from ucode.databricks import AnthropicModelCatalog
from ucode.managed_files import OS

PINNED_MODEL = "global.anthropic.claude-haiku-4-5-20251001-v1:0"


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_auto_window_respects_limits_and_native_settings(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(claude, "native_settings_paths", lambda: (path,))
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
    monkeypatch.setattr(launcher, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        claude.shutil, "which", lambda name: str(tmp_path / "Claude Code" / "claude.exe")
    )
    return path, settings


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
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
    assert signals == ([signal.SIGINT] if outcome == "interrupt" else [])
    assert len(seen) == 1
    assert not seen[0].parent.exists()
    assert saved_path.read_bytes() == saved_bytes


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("spawn_failure", [False, True])
def test_windows_relayed_settings_and_proxy_are_cleaned_up(
    large_settings, monkeypatch, spawn_failure
):
    saved_path, original = large_settings
    saved_bytes = saved_path.read_bytes()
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
                "ANTHROPIC_AUTH_TOKEN": "",
                "ANTHROPIC_API_KEY": "",
            },
            **caller,
        }
        assert argv[1:3] == ["--setting-sources", "project,local"]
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


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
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
    ) as argv:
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


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_simultaneous_launches_keep_separate_settings(large_settings):
    saved_path, _ = large_settings
    saved_bytes = saved_path.read_bytes()
    with claude._claude_launch_argv(
        "claude", [], settings_override={"env": {"ANTHROPIC_MODEL": "first-model"}}
    ) as first:
        first_path = Path(first[first.index("--settings") + 1])
        with claude._claude_launch_argv(
            "claude", [], settings_override={"env": {"ANTHROPIC_MODEL": "second-model"}}
        ) as second:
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


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("platform", [OS.LINUX, OS.MACOS])
def test_posix_launch_keeps_inline_settings(large_settings, monkeypatch, platform):
    _, original = large_settings
    monkeypatch.setattr(claude, "current_os", lambda: platform)
    with claude._claude_launch_argv("claude", ["--settings", "{}", "--print", "hello"]) as argv:
        assert json.loads(argv[argv.index("--settings") + 1]) == original
        assert argv[-2:] == ["--print", "hello"]


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("platform", [OS.LINUX, OS.MACOS, OS.WINDOWS])
def test_relayed_inline_settings_are_private_and_cleaned_up(large_settings, monkeypatch, platform):
    saved_path, _ = large_settings
    saved_path.write_text(json.dumps({"env": {"UNRELATED_SECRET": "saved-secret"}}))
    monkeypatch.setattr(claude, "current_os", lambda: platform)
    caller = {"hooks": {"SessionStart": [{"hooks": [{"type": "command"}]}]}}

    with claude._claude_launch_argv(
        "claude", ["--settings", json.dumps(caller)], relayed=True
    ) as argv:
        settings_path = Path(argv[argv.index("--settings") + 1])
        assert all("saved-secret" not in argument for argument in argv)
        assert not argv[argv.index("--settings") + 1].startswith("{")
        if sys.platform != "win32":
            assert settings_path.stat().st_mode & 0o777 == 0o600
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        assert settings["env"]["UNRELATED_SECRET"] == "saved-secret"
        assert settings["hooks"] == caller["hooks"]
    assert not settings_path.parent.exists()


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_short_windows_launch_keeps_inline_settings(large_settings):
    saved_path, _ = large_settings
    saved_path.write_text('{"env":{"USER_SETTING":"keep"}}', encoding="utf-8")
    with claude._claude_launch_argv(
        "claude", [], settings_override={"env": {"ANTHROPIC_MODEL": PINNED_MODEL}}
    ) as argv:
        assert json.loads(argv[argv.index("--settings") + 1]) == {
            "env": {"USER_SETTING": "keep", "ANTHROPIC_MODEL": PINNED_MODEL}
        }
