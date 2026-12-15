"""Auto validation through real native confirmations; external validation and Messages are fixtures."""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from tests.integration.utils.terminal import AgentTerminal, PosixPty
from tests.native_claude.messages_api import messages_api
from ucode.agents.claude_auto import auto_variant
from ucode.constants import SMART_ROUTING_ENV_KEYS
from ucode.skills import SMART_ROUTER_SKILL, install_skill
from ucode.smart_routing import session_env
from ucode.smart_routing.v2 import (
    _claude_mod_launch_args,
    _claude_mod_launch_options,
    _write_routed_claude_plugin,
)

MAIN = "claude-sonnet-4-6"
MANUAL = "claude-opus-4-6"
ALIAS = auto_variant({"model": MAIN})
MANUAL_ALIAS = auto_variant({"model": MANUAL})
FAILED = {
    "routing_disabled": True,
    "validation_failed": True,
    "validation_failure_reason": "Controlled HTTP 503",
}
UNSUPPORTED = {
    "routing_disabled": True,
    "routing_unsupported_reason": "insufficient_eligible_options",
}
FAILED_BAD_REQUEST = {**FAILED, "validation_failure_reason": "Controlled HTTP 400"}
SUPPORTED = {"routing_disabled": False}
FORM = "Why are you turning Smart Router off?"
CHOOSER = "Subagents will be smart routed."
AUTO_VALIDATION_CASES = (
    "feedback-failed-cancel",
    "feedback-unsupported-submit",
    "watcher-error-startup-auto",
    "watcher-error-polling-auto",
    "watcher-error-startup-manual",
    "held-static-main",
    "warning-failed-same-model",
    "warning-unsupported-same-model",
    "feedback-before-restore",
    "feedback-before-form",
    "feedback-placement-failure",
    "auto-during-feedback-submit",
    "stale-menu-idle",
    "stale-menu-active",
    "stale-menu-active-newer-manual",
    "blocked-fallback-retry",
    "unsupported-skipped-guard",
    "narrow-picker-retry",
    "pending-public-retry",
    "static-active-entry",
)


def _write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


@contextmanager
def _interactive(binary, root, api, *, model=ALIAS, startup=None, static=False):
    root.mkdir()
    flags = {
        "ENABLE_SMART_ROUTING_V2": "0",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
        "ENABLE_SMART_ROUTER_ORCHESTRATOR": "0",
        "ENABLE_SMART_ROUTER_AUTO_MODE": "1",
        "ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI": "0",
        "SMART_ROUTER_CONFIG_VERSION": "subagent_auto_v0",
        "ISAAC_SMART_ROUTER_FEEDBACK": "1",
        "ISAAC_LAUNCH_MODE": "cli",
        "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
    }
    controls = session_env.start_session(flags, directory=root)
    _write(controls, dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"))
    validation = controls.with_suffix(".validation.json")
    if startup is not None:
        _write(validation, startup)
    validator = root / "external.py"
    validator.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, time\nfrom pathlib import Path\n"
        "root = Path(__file__).parent\n"
        "operation = sys.argv[1]\n"
        'if operation == "validate":\n'
        '    with (root / "validations.jsonl").open("a") as log: log.write("{}\\n")\n'
        "    deadline = time.monotonic() + 15\n"
        '    while (root / "hold-validation").exists():\n'
        '        assert time.monotonic() < deadline, "Validation gate timed out"\n'
        "        time.sleep(0.01)\n"
        '    (root / "validation-finished").touch()\n'
        '    print((root / "verdict.json").read_text())\n'
        'elif operation == "logs":\n'
        '    (root / "validation-recorded").touch()\n'
        "else:\n"
        '    with (root / "feedback-calls.jsonl").open("a") as log: log.write(json.dumps(sys.argv[1:]) + "\\n")\n',
        encoding="utf-8",
    )
    validator.chmod(0o700)
    _write(root / "verdict.json", SUPPORTED)
    plugin = root / "plugin"
    _write_routed_claude_plugin(plugin, [])
    probe = root / "probe"
    (probe / "hooks").mkdir(parents=True)
    (probe / ".claude-plugin").mkdir()
    _write(
        probe / ".claude-plugin/plugin.json",
        {
            "name": "auto-validation-probe",
            "version": "1.0.0",
            "description": "Auto native test observer",
        },
    )
    (probe / "hooks/auto_validation_probe.ts").write_text(
        Path(__file__)
        .with_name("auto_validation_probe.ts")
        .read_text()
        .replace("ug-auto-probe-sonnet", ALIAS),
        encoding="utf-8",
    )
    (probe / "hooks/hooks.json").write_text('{"modules":["./auto_validation_probe.ts"]}')
    auto = {
        "model": ALIAS,
        "mainModel": MAIN,
        "description": "Auto native validation fixture",
        "storeKey": "probe-main",
        "models": [
            {"model": MAIN, "label": "Sonnet 4.6", "autoModel": ALIAS},
        ],
    }
    if static:
        auto["staticModel"] = ALIAS
        auto["models"].append({"model": MANUAL, "label": "Opus 4.6", "autoModel": MANUAL_ALIAS})
    options = {
        **_claude_mod_launch_options(flags, config_version="subagent_auto_v0"),
        "orchestratorInstructions": "",
        "autoPicker": json.dumps(auto),
        "routeCommand": [],
        "startupValidation": "1",
        "validateCommand": [sys.executable, str(validator), "validate"],
        "logsCommand": [sys.executable, str(validator), "logs"],
        "isaacExecutable": str(validator),
        "isaacFeedbackDirectory": str(root / "feedback"),
    }
    settings = {
        "env": flags,
        "pluginConfigs": {"ug-smart-router": {"options": options}},
        "modelOverrides": {ALIAS: MAIN, MANUAL_ALIAS: MANUAL},
        "availableModels": [ALIAS, MAIN, MANUAL, MANUAL_ALIAS],
        "modelPicker": {
            "replaceBuiltInOptions": True,
            "options": [
                {"model": ALIAS, "label": "Auto", "description": "Smart routed"},
                {"model": MAIN, "label": "Sonnet 4.6"},
                {"model": MANUAL, "label": "Opus 4.6"},
            ],
        },
    }
    settings_path = root / "settings.json"
    _write(settings_path, settings)
    command = [
        binary,
        "--setting-sources",
        "user",
        "--settings",
        str(settings_path),
        "--model",
        model,
        "--permission-mode",
        "default",
        "--plugin-dir",
        str(probe),
        "--plugin-dir",
        str(plugin),
        *_claude_mod_launch_args(options),
    ]
    if Path("/etc/claude-code/managed-settings.json").exists():
        bwrap = shutil.which("bwrap")
        assert bwrap, "Host managed policy requires child-only bwrap isolation"
        policy = root / "policy"
        policy.mkdir()
        _write(policy / "managed-settings.json", {})
        command = [
            bwrap,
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
            *command,
        ]
    home = root / "home"
    home.mkdir()
    install_skill(SMART_ROUTER_SKILL, "claude", home)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "TERM": "xterm-256color",
        "LANG": "C.UTF-8",
        "ANTHROPIC_BASE_URL": api,
        "ANTHROPIC_API_KEY": "fixture-dummy-key",
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_ELEGANT_MEADOW": "1",
        "CLAUDE_CODE_MAX_RETRIES": "0",
    }
    terminal = AgentTerminal(
        SimpleNamespace(home=home, cwd=root, env=env), "claude", command, "auto"
    )
    assert isinstance(terminal.child, PosixPty)
    terminal.child.child.setwinsize(60, 160)
    terminal.screen.resize(columns=160)
    try:
        terminal.boot(timeout=30)
        if "Do you want to use this API key?" in terminal.visible:
            terminal.send("\x1b[A\r", "accept disposable fixture API key")
        terminal.boot(timeout=30)
        terminal.wait_for(lambda text: "for shortcuts" in text, "interactive prompt")
        yield terminal, controls
    finally:
        terminal.child.kill()
        _write(root / "terminal-actions.json", terminal.actions)
        (root / "terminal.txt").write_text(terminal.visible, encoding="utf-8")


def _receipts(root):
    return [
        json.loads(path.read_text())
        for path in sorted(
            (root / "probe").glob("confirmation-*.json"),
            key=lambda path: int(path.stem.rpartition("-")[2]),
        )
    ]


def _wait_model(terminal, root, expected, *, after=0):
    def accepted(_screen):
        try:
            receipts = _receipts(root)
            if len(receipts) <= after:
                return False
            receipt = receipts[-1]
            content = "\n".join(
                block["text"] for block in receipt["content"] if block["type"] == "text"
            )
            return receipt["model"] == expected and any(
                content.startswith(f"<local-command-stdout>{prefix}")
                for prefix in ("Set model to ", "Kept model as ", "Auto mode:")
            )
        except json.JSONDecodeError:
            return False

    terminal.wait_for(accepted, f"native confirmation of {expected}")


def _task_requests(requests, prompt):
    matched = []
    for request in requests:
        if not request.get("stream") or not request.get("tools"):
            continue
        user = next(
            (message for message in reversed(request["messages"]) if message["role"] == "user"),
            {},
        )
        if any(
            block.get("type") == "text" and block.get("text") == prompt
            for block in user.get("content", [])
        ):
            matched.append(request)
    return matched


def _state(terminal, root):
    request = str(len(list((root / "probe").glob("state-*.json"))) + 1)
    path = root / "probe" / f"state-{request}.json"
    (root / "probe/inspect").write_text(request)
    terminal.wait_for(lambda _: path.exists() and path.stat().st_size > 0, "native state observer")
    return json.loads(path.read_text())


def _routing(terminal, controls, enabled):
    terminal.wait_for(
        lambda _: session_env.session_routing_enabled(controls) == enabled,
        f"routing {'ON' if enabled else 'OFF'}",
    )


def _start_turn(terminal, requests, inference):
    inference.clear()
    terminal.submit("Reply briefly without tools.")
    terminal.wait_for(
        lambda _: _task_requests(requests, "Reply briefly without tools."), "native turn running"
    )


def _picker_auto(terminal):
    terminal.submit("/model")
    terminal.choose("Select model", "Auto")


def check_auto_validation_case(native_binary, tmp_path, case):
    assert case in AUTO_VALIDATION_CASES, case
    root = tmp_path / "auto-validation"
    startup = 1 if case.startswith("watcher-error-startup") else None
    model = MANUAL if case.endswith("manual") or case == "held-static-main" else ALIAS
    if case.startswith("stale-menu-") or case in {
        "unsupported-skipped-guard",
        "narrow-picker-retry",
        "static-active-entry",
    }:
        model = MANUAL
    inference = threading.Event()
    inference.set()

    def reply(request):
        if request.get("stream"):
            assert inference.wait(20), "Native inference gate was not released"
        return {
            "usage": {"input_tokens": 20, "output_tokens": 4},
            "content": [{"type": "text", "text": "Native fixture task complete."}],
        }

    with (
        messages_api(reply) as (api, requests),
        _interactive(
            native_binary,
            root,
            api,
            model=model,
            startup=startup,
            static=case in {"held-static-main", "pending-public-retry", "static-active-entry"},
        ) as (terminal, controls),
    ):
        _write(root / "case.json", case)
        validation = controls.with_suffix(".validation.json")
        probe = root / "probe"
        calls = root / "validations.jsonl"
        verdict = root / "verdict.json"
        if case.startswith("feedback-") or case == "auto-during-feedback-submit":
            terminal.submit("Reply briefly without tools.")
            terminal.wait_for(
                lambda text: "Native fixture task complete." in text, "completed task"
            )
            assert any(request["model"] == MAIN for request in requests)
            phase = {
                "feedback-before-restore": "restore",
                "feedback-before-form": "feedback",
                "feedback-placement-failure": "restore",
            }.get(case)
            if phase:
                (probe / f"pause-{phase}").touch()
            if case == "feedback-placement-failure":
                (probe / "refuse-feedback").touch()
            terminal.submit("/model")
            terminal.choose("Select model", "Opus 4.6")
            terminal.wait_for(
                lambda text: (
                    "Yes, switch to" in text or "Auto mode:" in text or "Set model to" in text
                ),
                "native model result",
            )
            if "Yes, switch to" in terminal.visible:
                terminal.send("\r", "accept native model switch")
            if phase:
                terminal.wait_for(
                    lambda _: (probe / f"entered-{phase}").exists(), f"native {phase} gate"
                )
                held = MANUAL if phase == "restore" else ALIAS
                assert json.loads((probe / f"entered-{phase}").read_text())["model"] == held
                _write(validation, FAILED)
                _routing(terminal, controls, False)
                assert _state(terminal, root)["model"] == held
                assert FORM not in terminal.visible and "Switching to" not in terminal.visible
                (probe / f"release-{phase}").touch()
            if case == "feedback-placement-failure":
                terminal.wait_for(lambda _: (probe / "toast.json").exists(), "placement error")
                toast = (probe / "toast.json").read_text()
                assert "Retry selecting a model in /model" in toast
                assert "Smart Router is" not in toast
            else:
                terminal.wait_for(lambda text: FORM in text, "feedback form after Auto restoration")
                _wait_model(terminal, root, ALIAS)
                assert _state(terminal, root)["model"] == ALIAS
                if case == "feedback-unsupported-submit":
                    (probe / "request-off").touch()
                    result_path = probe / "off-result.json"
                    terminal.wait_for(
                        lambda _: result_path.exists() and result_path.stat().st_size > 0,
                        "explicit off while the model-picker feedback form is open",
                    )
                    reply = json.loads(result_path.read_text())
                    assert "error" not in reply, reply
                    assert "Use /model auto" in reply.get("text", ""), reply
                    state = _state(terminal, root)
                    assert state["model"] == ALIAS and "auto-main" in state["panes"]
                    assert session_env.session_routing_enabled(controls)
                    assert FORM in terminal.visible
                    assert not (root / "feedback-calls.jsonl").exists()
                if case == "auto-during-feedback-submit":
                    (probe / "pause-off").touch()
                else:
                    if not phase:
                        _write(validation, UNSUPPORTED if case.endswith("submit") else FAILED)
                    _routing(terminal, controls, False)
                    assert FORM in terminal.visible and "Switching to" not in terminal.visible
                    assert _state(terminal, root)["model"] == ALIAS
                submit = case in {"feedback-unsupported-submit", "auto-during-feedback-submit"}
                terminal.send(
                    "The routed model was too slow\r" if submit else "\t\r",
                    "submit feedback" if submit else "cancel pending manual choice",
                )
                if case == "auto-during-feedback-submit":
                    terminal.wait_for(
                        lambda _: (probe / "entered-off").exists(), "pending OFF save"
                    )
                    terminal.submit("/auto-validation-auto")
                    terminal.wait_for(
                        lambda _: (probe / "auto-dispatched").exists(),
                        "concurrent Auto command",
                    )
                    (probe / "release-off").touch()
            target = (
                MANUAL
                if case in {"feedback-unsupported-submit", "auto-during-feedback-submit"}
                else MAIN
            )
            _wait_model(terminal, root, target)
            _routing(terminal, controls, False)
            terminal.wait_for(lambda text: FORM not in text, "feedback closed")
            if case != "feedback-placement-failure":
                assert ("Switching to" in terminal.visible) == (target == MAIN)
            assert CHOOSER not in terminal.visible
            assert "Could not turn Smart Router off" not in terminal.visible
        elif case == "static-active-entry":
            _start_turn(terminal, requests, inference)
            _picker_auto(terminal)
            terminal.wait_for(
                lambda text: "Auto · API Usage Billing" in text, "static Auto selected during turn"
            )
            assert not calls.exists()
            _write(validation, SUPPORTED)
            _routing(terminal, controls, True)
            assert _state(terminal, root)["model"] == ALIAS
            inference.set()
            terminal.wait_for(
                lambda text: "Native fixture task complete." in text and "Auto (Opus 4.6)" in text,
                "static Auto preserves the nondefault entry model",
            )
            prompt = "Reply again on the preserved static entry without tools."
            terminal.submit(prompt)
            terminal.wait_for(
                lambda _: _task_requests(requests, prompt), "native static entry request"
            )
            assert all(r["model"] == MANUAL for r in _task_requests(requests, prompt))
            terminal.wait_for(
                lambda text: text.count("Native fixture task complete.") >= 2,
                "static entry task completed",
            )
            assert "Auto (Opus 4.6)" in terminal.visible
            assert _state(terminal, root)["model"] == ALIAS
            assert not calls.exists()
            _routing(terminal, controls, True)
        elif case.startswith("stale-menu-"):
            active = case != "stale-menu-idle"
            if active:
                _start_turn(terminal, requests, inference)
            terminal.submit("/model")
            terminal.wait_for(lambda text: "Select model" in text, "picker before validation")
            _write(validation, FAILED_BAD_REQUEST)
            terminal.wait_for(
                lambda _: (root / "validation-recorded").exists(), "startup failure recorded"
            )
            assert not calls.exists()
            _write(verdict, FAILED_BAD_REQUEST)
            terminal.choose("Select model", "Auto")
            if "Yes, switch to" in terminal.visible:
                terminal.send("\r", "accept native cache confirmation")
            assert CHOOSER not in terminal.visible
            if active:
                terminal.wait_for(
                    lambda text: "Auto · API Usage Billing" in text, "Auto selected during turn"
                )
                assert "Switching to" not in terminal.visible
                assert not calls.exists()
                if case.endswith("newer-manual"):
                    terminal.submit(f"/model {MANUAL}")
                    terminal.wait_for(
                        lambda text: "Opus 4.6 · API Usage Billing" in text, "newer manual choice"
                    )
                    assert _state(terminal, root)["model"] == MANUAL
                inference.set()
                terminal.wait_for(
                    lambda text: "Native fixture task complete." in text, "native turn finished"
                )
            if case.endswith("newer-manual"):
                assert _state(terminal, root)["model"] == MANUAL
                assert not calls.exists()
                prompt = "Reply again briefly without tools."
                terminal.submit(prompt)
                terminal.wait_for(
                    lambda _: _task_requests(requests, prompt), "next native manual request"
                )
                assert all(r["model"] == MANUAL for r in _task_requests(requests, prompt))
                terminal.wait_for(
                    lambda text: text.count("Native fixture task complete.") >= 2,
                    "second native manual task completed",
                )
                assert _state(terminal, root)["model"] == MANUAL
                assert not calls.exists()
                assert "Switching to" not in terminal.visible
                assert CHOOSER not in terminal.visible
                return
            terminal.wait_for(lambda _: calls.exists(), "explicit retry")
            _routing(terminal, controls, False)
            assert len(calls.read_text().splitlines()) == 1
            before_fallback = 0
            if case == "stale-menu-active":
                terminal.wait_for(
                    lambda text: (
                        "Switching to Sonnet 4.6." in text and "Yes, switch to Sonnet 4.6" in text
                    ),
                    "automatic fallback reaches native cache-change consent",
                )
                terminal.wait_for(
                    lambda _: (probe / "fallback-request.json").exists(),
                    "automatic fallback command requested",
                )
                assert json.loads((probe / "fallback-request.json").read_text()) == {
                    "model": MAIN,
                    "origin": {"kind": "plugin", "name": "ug-smart-router"},
                }
                assert FORM not in terminal.visible
                assert not (root / "feedback-calls.jsonl").exists()
                assert len(calls.read_text().splitlines()) == 1
                _routing(terminal, controls, False)
                before_fallback = len(_receipts(root))
                terminal.send("\r", "accept native cache-change consent after automatic fallback")
            _wait_model(terminal, root, MAIN, after=before_fallback)
            assert all(receipt["feedback"] == "1" for receipt in _receipts(root))
            terminal.wait_for(lambda text: CHOOSER not in text, "chooser closed after retry")
            assert FORM not in terminal.visible
            assert not (root / "feedback-calls.jsonl").exists()
        elif case == "unsupported-skipped-guard":
            _write(validation, UNSUPPORTED)
            terminal.wait_for(
                lambda _: (root / "validation-recorded").exists(), "unsupported verdict"
            )
            (probe / "skip-auto-guard").touch()
            _picker_auto(terminal)
            terminal.wait_for(
                lambda _: (probe / "auto-guard-skipped").exists(), "leading native hook"
            )
            _wait_model(terminal, root, MAIN)
            _routing(terminal, controls, False)
            assert not calls.exists()
            assert _receipts(root)[-1]["autoPanes"] == 0
            assert CHOOSER not in terminal.visible
        elif case == "blocked-fallback-retry":
            (probe / "block-fallback").touch()
            _write(validation, FAILED)
            terminal.wait_for(
                lambda text: "blocked by a PreModelSwitch hook" in text, "native fallback rejection"
            )
            _routing(terminal, controls, False)
            confirmations = _receipts(root)
            assert confirmations and all(receipt["model"] == ALIAS for receipt in confirmations)
            assert not calls.exists()
            before_retry = len(_receipts(root))
            terminal.submit("/model auto")
            terminal.wait_for(lambda _: calls.exists(), "same-alias Auto retry")
            _routing(terminal, controls, True)
            _wait_model(terminal, root, ALIAS, after=before_retry)
            assert len(calls.read_text().splitlines()) == 1
        elif case == "narrow-picker-retry":
            terminal.child.child.setwinsize(30, 80)
            terminal.screen.resize(lines=30, columns=80)
            _write(validation, FAILED)
            terminal.wait_for(
                lambda _: (root / "validation-recorded").exists(), "manual startup failure"
            )
            _routing(terminal, controls, False)
            assert _state(terminal, root)["model"] == MANUAL
            (root / "hold-validation").touch()
            _write(verdict, FAILED)
            before_retry = len(_receipts(root))
            terminal.submit("/model")
            terminal.wait_for(lambda text: "Select model" in text, "narrow native picker")
            assert CHOOSER not in terminal.visible
            assert FORM not in terminal.visible
            assert not calls.exists()
            terminal.choose("Select model", "Auto")
            terminal.wait_for(
                lambda text: CHOOSER in text, "narrow Auto chooser while retry pending"
            )
            _routing(terminal, controls, True)
            reserved = _state(terminal, root)
            assert "auto-models" in reserved["panes"]
            assert "auto-main" in reserved["seats"]
            assert not (probe / "toast.json").exists()
            assert FORM not in terminal.visible
            assert len(calls.read_text().splitlines()) == 1
            (root / "hold-validation").unlink()
            _wait_model(terminal, root, MAIN, after=before_retry)
            _routing(terminal, controls, False)
            terminal.wait_for(
                lambda text: CHOOSER not in text, "narrow chooser closed after failure"
            )
        elif case == "pending-public-retry":
            _write(validation, FAILED)
            _wait_model(terminal, root, MAIN)
            (root / "hold-validation").touch()
            terminal.submit("/model auto")
            terminal.wait_for(lambda _: calls.exists(), "pending explicit retry")
            _routing(terminal, controls, True)
            terminal.wait_for(lambda text: CHOOSER in text, "chooser before validation returns")
            assert "currently Sonnet 4.6" in terminal.visible
            assert not (root / "validation-finished").exists()
            assert "\nunity gateway smart router" not in terminal.visible
            (root / "hold-validation").unlink()
            terminal.wait_for(
                lambda _: (root / "validation-finished").exists(), "supported retry completed"
            )
            _routing(terminal, controls, True)
            assert len(calls.read_text().splitlines()) == 1
        elif case.startswith("watcher-error-"):
            if "polling" in case:
                _write(validation, 1)
            terminal.wait_for(
                lambda _: (probe / "watcher-consumed").exists(),
                "malformed watcher input consumed",
            )
            _routing(terminal, controls, False)
            assert not calls.exists()
            if model == ALIAS:
                _wait_model(terminal, root, MAIN)
                assert "couldn't validate" in terminal.visible
            else:
                assert _state(terminal, root)["model"] == MANUAL
                assert "couldn't validate" not in terminal.visible
                assert "Switching to" not in terminal.visible
            _picker_auto(terminal)
            terminal.wait_for(lambda text: CHOOSER in text, "retry after watcher failure")
            _routing(terminal, controls, True)
            terminal.wait_for(
                lambda _: (root / "validation-finished").exists(), "watcher retry finished"
            )
            assert len(calls.read_text().splitlines()) == 1
        elif case == "held-static-main":
            terminal.submit("/model")
            terminal.wait_for(lambda text: "Select model" in text, "native picker")
            _write(validation, FAILED)
            _routing(terminal, controls, False)
            _write(verdict, FAILED)
            terminal.choose("Select model", "Auto")
            terminal.wait_for(lambda _: calls.exists(), "held-model retry")
            _wait_model(terminal, root, MANUAL)
            _routing(terminal, controls, False)
        else:
            _write(validation, FAILED if "failed" in case else UNSUPPORTED)
            _wait_model(terminal, root, MAIN)
            _routing(terminal, controls, False)
            warning = "couldn't validate" if "failed" in case else "smart routing unsupported"
            terminal.wait_for(
                lambda text: warning in text and CHOOSER not in text,
                "fallback warning with rejected chooser closed",
            )
            receipts = _receipts(root)
            receipt = receipts[-1]
            assert receipt["origin"] == {"kind": "plugin", "name": "ug-smart-router"}
            before_manual = len(receipts)
            terminal.submit(f"/model {MAIN}")
            _wait_model(terminal, root, MAIN, after=before_manual)
            assert _receipts(root)[-1]["content"][0]["text"].startswith(
                "<local-command-stdout>Set model to "
            )
            terminal.wait_for(
                lambda text: warning not in text and "smart router OFF" in text,
                "same-model confirmation clears warning",
            )
