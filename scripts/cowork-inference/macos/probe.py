import json
import os
import runpy
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from controls import (
    NEW_TASK_PAGE,
    claude_unavailable_details,
    first_label_with_prefix,
    matches_labels,
    model_option_label,
)
from diagnostics import ProbeStopped, redact
from terminal import PROBE_TIMEOUT_SECONDS

from ucode.os_compatibility import subprocess_cross_os as process

desktop_model_id = runpy.run_path(
    str(Path(__file__).parents[3] / "tests/integration/utils/model_discovery.py")
)["claude_desktop_model_id"]

MODEL = os.environ.get("UG_COWORK_MODEL") or "system.ai.claude-haiku-4-5"
PROVIDER = os.environ.get("UG_COWORK_PROVIDER", "")
RELAY = os.environ.get("UG_COWORK_RELAY") == "true"
MCP_SERVICE = (
    json.loads((Path(__file__).parents[1] / "task-fixture.json").read_text())["mcpService"]
    if os.environ.get("UG_COWORK_MCP") == "true"
    else ""
)
DESKTOP_PROFILE = Path(
    "Library/Application Support/Claude-3p/configLibrary/5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6.json"
)
MODEL_LABEL_SUFFIXES = ("", " Extended", " Low", " Medium", " High", " Max")
EXIT_BUSY_TIMEOUT_SECONDS = 90
# Hosted macOS runners cannot boot Cowork's VM. When its guest connection times out, Desktop
# reinstalls the workspace and relaunches itself after up to a minute of VM shutdown.
VM_LOG = Path("Library/Logs/Claude-3p/cowork_vm_node.log")
VM_RESTART_MARKER = "[VM:start] Auto-reinstalling workspace after startup failure"
VM_RESTART_GRACE_SECONDS = 120
PROMPT = (
    "Reply with only the digits for forty-eight thousand two hundred thirteen. Do not use tools."
)
TEMP = Path(os.environ["RUNNER_TEMP"])
BASE_EVIDENCE = TEMP / "macos-cowork-evidence"
EVIDENCE = BASE_EVIDENCE


def save(name, text):
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        safe_text = redact(text)
    else:
        safe_value = redact_json_value(value)
        safe_text = text if safe_value == value else json.dumps(safe_value)
    (EVIDENCE / name).write_text(safe_text)


def ui(*args, wait_until_enabled=True, timeout=45):
    if wait_until_enabled and args[0] in ("click", "type"):
        wait_for(args[1], enabled=True)
    deadline = globals().get("ui_deadline")
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("UI operation deadline expired")
        timeout = min(timeout, remaining)
    result = process.run(
        [str(TEMP / "desktop-ui"), *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=timeout,
    )
    if result.returncode:
        error = result.stderr.strip()
        unavailable = claude_unavailable_details(error)
        if unavailable is not None:
            kind, ax_status = unavailable
            path = EVIDENCE / "accessibility-failures.jsonl"
            try:
                if not path.exists() or path.stat().st_size < 16_384:
                    event = {
                        "at": datetime.now(UTC).isoformat(),
                        "operation": args[0]
                        if args[0] in {"pid", "snapshot", "click", "click-last", "type"}
                        else "other",
                        "kind": kind,
                        "ax_status": ax_status,
                    }
                    with path.open("a", encoding="utf-8") as output:
                        output.write(json.dumps(event) + "\n")
            except ProbeStopped:
                raise
            except OSError:
                pass
        if args != ("click", "Show sidebar") or error != "AXPress failed for Show sidebar: -25202":
            raise RuntimeError(error)
        # Expanding the sidebar can invalidate its AX element before AXPress returns.
        try:
            wait_for("Hide sidebar", enabled=True, role="AXButton", timeout=timeout)
        except ProbeStopped:
            raise
        except (OSError, RuntimeError) as exc:
            raise RuntimeError(error) from exc
    recovery = globals().get("ui_recovery")
    if recovery and args == ("snapshot",):
        recovery.check_snapshot_context(result.stdout)
    return result.stdout


def redact_json_value(value):
    if isinstance(value, dict):
        return {redact(key): redact_json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_json_value(item) for item in value]
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (ValueError, RecursionError):
            return redact(value)
        if not isinstance(decoded, (dict, list)):
            return redact(value)
        redacted = redact_json_value(decoded)
        # Keep clean embedded JSON byte-for-byte; only re-encode when redaction changed it.
        return value if redacted == decoded else json.dumps(redacted)
    return value


def record_wait(condition, started, observation):
    state = redact_json_value(
        {
            "condition": condition,
            "elapsedSeconds": round(time.monotonic() - started, 1),
            "lastObservation": observation,
        }
    )
    (EVIDENCE / "wait-state.json").write_text(json.dumps(state, indent=2))
    print("Cowork wait: " + json.dumps(state)[:1000], flush=True)


def vm_restart_checkpoint():
    try:
        lines = (Path.home() / VM_LOG).read_text(errors="replace").splitlines()
    except OSError:
        return None
    return next((line for line in reversed(lines) if VM_RESTART_MARKER in line), None)


def vm_restarts():
    try:
        return (Path.home() / VM_LOG).read_text(errors="replace").count(VM_RESTART_MARKER)
    except OSError:
        return 0


# Probe-wide, so a restart that starts between two waits still extends the next one.
handled_vm_restarts = vm_restarts()


def wait_for(label, timeout=60, require_all=False, enabled=False, role=None):
    global handled_vm_restarts
    started = time.monotonic()
    deadline = min(started + timeout, globals().get("ui_deadline", float("inf")))
    next_log = started + 30
    condition = {
        "labels": sorted(label) if not isinstance(label, str) else label,
        "requireAll": require_all,
        "enabled": enabled,
    }
    if role is not None:
        condition["role"] = role
    last = ""
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            last = ui("snapshot", timeout=min(45, remaining))
            if matches_labels(last, label, require_all=require_all, enabled=enabled, role=role):
                return last
            if recovery := globals().get("ui_recovery"):
                recovery.readiness_interrupted()
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            if (recovery := globals().get("ui_recovery")) and recovery.transient(exc):
                raise
            last = str(exc)
        count = vm_restarts()
        restarted = count > handled_vm_restarts
        # A rotated log lowers the count; rebase so the next marker still registers.
        handled_vm_restarts = count
        if restarted:
            grace = VM_RESTART_GRACE_SECONDS
            # One grace period per wait, even if Desktop keeps failing VM startup.
            extended = min(time.monotonic() + grace, started + timeout + grace)
            if extended > deadline:
                deadline = min(extended, globals().get("ui_deadline", float("inf")))
                print(
                    "Cowork wait extended: Desktop is relaunching after a VM startup failure",
                    flush=True,
                )
        if time.monotonic() >= next_log:
            record_wait(condition, started, last)
            next_log = time.monotonic() + 30
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    record_wait(condition, started, last)
    save("last-ui.json", last)
    raise RuntimeError(f"Timed out waiting for {label}")


def open_cowork():
    navigation_labels = ("Cowork", "Scheduled")
    navigation = wait_for((*navigation_labels, "Show sidebar"), enabled=True)
    if not matches_labels(navigation, navigation_labels, enabled=True):
        try:
            ui("click", "Show sidebar", wait_until_enabled=False)
        except RuntimeError as exc:
            if str(exc) != "Control unavailable: Show sidebar":
                raise
        navigation = wait_for(navigation_labels, enabled=True)
    save("navigation-ui.json", navigation)
    if matches_labels(navigation, "Cowork", enabled=True):
        ui("click", "Cowork")
    wait_for(NEW_TASK_PAGE, role="AXWebArea")
    return wait_for(("Scheduled", "Write your prompt to Claude", "Start task"), require_all=True)


def select_model(snapshot, label):
    """Select the target model in Cowork, returning the picker label Desktop opened with."""
    selected_labels = {f"Model: {label}{suffix}" for suffix in MODEL_LABEL_SUFFIXES}
    initial = first_label_with_prefix(snapshot, "Model: ")
    if initial is None:
        raise RuntimeError("Cowork did not show a model picker")
    # Desktop starts on its own default model, which is not the target for every provider service.
    if initial not in selected_labels:
        ui("click", initial)
        ui("click", wait_for_model_option(label))
        wait_for(selected_labels)
    return initial


def wait_for_model_option(label, timeout=60):
    deadline = min(time.monotonic() + timeout, globals().get("ui_deadline", float("inf")))
    snapshot = ""
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            snapshot = ui("snapshot", timeout=min(45, remaining))
            if option := model_option_label(snapshot, label):
                return option
            if recovery := globals().get("ui_recovery"):
                recovery.readiness_interrupted()
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            if (recovery := globals().get("ui_recovery")) and recovery.transient(exc):
                raise
            snapshot = str(exc)
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    save("last-ui.json", snapshot)
    raise RuntimeError(f"Timed out waiting for model option {label}")


def wait_for_followup_prompt(*, task_page=None):
    label = "Write your prompt to Claude"
    deadline = min(time.monotonic() + 60, globals().get("ui_deadline", float("inf")))
    busy_started = None
    busy_elapsed = 0.0
    busy_snapshot = last = ""
    next_busy_log = 0.0
    while True:
        now = time.monotonic()
        if now >= globals().get("ui_deadline", float("inf")):
            raise RuntimeError("Composer readiness deadline expired")
        remaining = (
            EXIT_BUSY_TIMEOUT_SECONDS - busy_elapsed - (now - busy_started)
            if busy_started is not None
            else deadline - now
        )
        if remaining <= 0:
            if busy_started is not None:
                save("last-ui.json", busy_snapshot)
                print(
                    f"Cowork exit-busy state timed out after {EXIT_BUSY_TIMEOUT_SECONDS}s",
                    flush=True,
                )
                raise RuntimeError(
                    f"Cowork exit-busy state did not clear within {EXIT_BUSY_TIMEOUT_SECONDS} seconds"
                )
            break
        try:
            last = ui("snapshot", timeout=min(45, remaining))
            busy = any(
                len(row) == 7
                and (
                    row[0] == "AXBusyIndicator"
                    or any(
                        marker in field.casefold()
                        for field in row[1:5]
                        for marker in ("cleanly exit", "finishing up")
                    )
                )
                for row in json.loads(last)
            )
            now = time.monotonic()
            if (
                busy_started is not None
                and busy_elapsed + now - busy_started >= EXIT_BUSY_TIMEOUT_SECONDS
            ):
                continue
            if busy:
                if busy_started is None:
                    busy_started = now
                    next_busy_log = now
                busy_snapshot = last
            elif busy_started is not None:
                elapsed = now - busy_started
                busy_elapsed += elapsed
                deadline += elapsed
                busy_started = None
                print(f"Cowork exit-busy state cleared after {busy_elapsed:.1f}s", flush=True)
            if (
                busy_started is None
                and matches_labels(last, label, enabled=True)
                and (task_page is None or matches_labels(last, task_page, role="AXWebArea"))
            ):
                return last
            if recovery := globals().get("ui_recovery"):
                recovery.readiness_interrupted()
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            if (recovery := globals().get("ui_recovery")) and recovery.transient(exc):
                raise
            last = str(exc)
            if (
                busy_started is not None or busy_elapsed
            ) and last == "Claude process is unavailable":
                save("last-ui.json", busy_snapshot)
                elapsed = busy_elapsed + (
                    time.monotonic() - busy_started if busy_started is not None else 0
                )
                print(
                    f"Cowork exit-busy state failed after {elapsed:.1f}s: Claude process unavailable",
                    flush=True,
                )
                raise RuntimeError(
                    "Claude process is unavailable after Cowork exit-busy state"
                ) from exc
        now = time.monotonic()
        if busy_started is not None and now >= next_busy_log:
            print(
                f"Cowork exit-busy state active for {busy_elapsed + now - busy_started:.1f}s",
                flush=True,
            )
            next_busy_log = now + 30
        remaining = (
            EXIT_BUSY_TIMEOUT_SECONDS - busy_elapsed - (now - busy_started)
            if busy_started is not None
            else deadline - now
        )
        time.sleep(min(2, max(0, remaining)))
    save("last-ui.json", last)
    raise RuntimeError(f"Timed out waiting for {label}")


def check_model_source(profile):
    if profile["inferenceProvider"] != "gateway":
        raise RuntimeError("Expected gateway inference")
    headers = profile.get("inferenceCustomHeaders", {})
    configured_provider = headers.get("Databricks-Model-Provider-Service") or ""
    if configured_provider != PROVIDER:
        raise RuntimeError(
            f"Desktop routes to model provider service {configured_provider!r}, expected {PROVIDER!r}"
        )
    if not PROVIDER and headers.get("Databricks-Model-Service-Parent-Schema") not in (
        None,
        "",
        "system.ai",
    ):
        raise RuntimeError("Expected system.ai schema")
    helper_args = profile.get("inferenceCredentialHelperArgs", [])
    if ("--relay" in helper_args) != RELAY:
        raise RuntimeError(f"Desktop credential helper relay mode should be {RELAY}")
    if ("--claude-binary" in helper_args) != RELAY:
        raise RuntimeError(f"Desktop credential helper Claude CLI binary should be {RELAY}")


def configured_model_label(profile):
    models = profile["inferenceModels"]
    target_id = MODEL if PROVIDER else desktop_model_id(MODEL)
    targets = [model for model in models if model["name"] == target_id]
    if len(targets) != 1:
        raise RuntimeError(f"Expected model missing or ambiguous: {MODEL}")
    label = targets[0].get("labelOverride") or target_id
    matching_labels = [
        model for model in models if (model.get("labelOverride") or model["name"]) == label
    ]
    if len(matching_labels) != 1:
        raise RuntimeError("Configured target model label is ambiguous")
    return label


def configure():
    workspace = os.environ.get("UCODE_TEST_WORKSPACE", "")
    if not workspace or not os.environ.get("DATABRICKS_BEARER"):
        raise RuntimeError("Existing CI workspace and bearer are required")
    if RELAY and not (PROVIDER and os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()):
        raise RuntimeError("A relay test requires a provider service and CLAUDE_CODE_OAUTH_TOKEN")
    config = Path.home() / ".databrickscfg"
    # Desktop gives connectors a near-empty environment, so MCP lanes use a PAT profile on disk.
    if MCP_SERVICE:
        minted = process.run(
            [
                sys.executable,
                str(Path(__file__).parents[1] / "desktop-pat.py"),
                "create",
                "--config",
                str(config),
                "--state",
                str(TEMP / "cowork-pat-id"),
            ],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        if minted.returncode or not minted.stdout.strip():
            save("desktop-pat-stderr.txt", minted.stderr)
            raise RuntimeError("Could not mint the Desktop PAT: " + redact(minted.stderr)[-500:])
        os.environ["UG_COWORK_PAT"] = minted.stdout.strip()
    else:
        config.write_text(f"[desktop-ci]\nhost = {workspace}\nauth_type = databricks-cli\n")
        config.chmod(0o600)
    result = process.run(
        [
            str(Path(sys.executable).parent / "ug"),
            "configure",
            "--profile",
            "desktop-ci",
            "--agents",
            "claude",
            "--disable-databricks-ai-tools",
            "--skip-upgrade",
            *(["--provider", PROVIDER] if PROVIDER else []),
            *(["--mcp", MCP_SERVICE] if MCP_SERVICE else []),
            *(["--use-pat"] if MCP_SERVICE else []),
        ],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=180,
    )
    save("configure.txt", result.stdout + result.stderr)
    if result.returncode:
        raise RuntimeError("UG configure failed; see configure.txt")
    profile = json.loads((Path.home() / DESKTOP_PROFILE).read_text())
    check_model_source(profile)
    label = configured_model_label(profile)
    save(
        "configuration.json",
        json.dumps(
            {
                "provider": "gateway",
                "modelProvider": PROVIDER,
                "relay": RELAY,
                "model": MODEL,
                "label": label,
            }
        ),
    )
    return label


def stop_probe(signum, _frame):
    raise ProbeStopped(f"Cowork probe stopped by {signal.Signals(signum).name}")


def main(private, capability="inference"):
    global EVIDENCE, probe_deadline, vm_recovery_ledger
    if sys.platform != "darwin" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Use a disposable macOS GitHub Actions runner")
    probe_deadline = time.monotonic() + PROBE_TIMEOUT_SECONDS
    vm_recovery_ledger = {"markers": vm_restarts(), "checkpoint": vm_restart_checkpoint()}
    baseline_evidence = EVIDENCE
    if capability != "inference":
        EVIDENCE = baseline_evidence / capability
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    report = {
        "model": MODEL,
        "modelProvider": PROVIDER,
        "relay": RELAY,
        "responseAsserted": False,
    }
    app = None
    task = None
    policy_backup = private / "desktop-profile.backup"
    profile_path = Path.home() / DESKTOP_PROFILE
    policy_script = Path(__file__).parents[1] / "desktop-policy.py"
    raw_log = private / "native.log"
    handlers = {sig: signal.signal(sig, stop_probe) for sig in (signal.SIGTERM, signal.SIGALRM)}
    signal.alarm(PROBE_TIMEOUT_SECONDS)
    try:
        if capability == "inference":
            model_label = configure()
            print("UG gateway profile configured", flush=True)
        else:
            import tasks

            model_label = json.loads((baseline_evidence / "configuration.json").read_text())[
                "label"
            ]
            if capability.startswith("routing-"):
                model_label = configured_model_label(json.loads(profile_path.read_text()))
            if capability == "mcp":
                process.run(
                    [
                        sys.executable,
                        str(policy_script),
                        "apply",
                        str(profile_path),
                        str(policy_backup),
                    ],
                    check=True,
                )
            task = tasks.prepare_task(capability, sys.modules[__name__])
            task["modelLabel"] = model_label
            save("task.json", json.dumps(task, indent=2))
            report.update(capability=capability, passed=False, submitted=False)
        if capability == "mcp":
            desktop_log = Path.home() / "Library/Logs/Claude-3p/main.log"
            log_offset, log_prefix = tasks.log_checkpoint(desktop_log)
        with os.fdopen(os.open(raw_log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as log:
            app = process.popen(
                [
                    "/Applications/Claude.app/Contents/MacOS/Claude",
                    "--force-renderer-accessibility",
                ],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
            )
        import tasks

        if capability == "mcp":
            deadline = time.monotonic() + 300
            tasks.wait_for_connector(desktop_log, log_offset, log_prefix, deadline)
        tasks.prepare_desktop(sys.modules[__name__], report, model_label, capability == "inference")
        report["coworkActivated"] = True
        print("Cowork task screen ready", flush=True)
        print("Cowork model selected", flush=True)
        if task:
            tasks.run_task(
                sys.modules[__name__], task, report, deadline if capability == "mcp" else None
            )
            if capability == "routing-on":
                tasks.run_session_toggles(sys.modules[__name__], task, report)
        else:
            import tasks

            snapshot = tasks.run_inference(sys.modules[__name__], report, model_label)
            save("response-ui.json", snapshot)
            report.update(responseAsserted=True, responseFinished=True, expectedResponse="48213")
    except Exception as exc:
        report["error"] = str(exc)
        report["responseAsserted"] = False
        print("Cowork probe error: " + redact(str(exc)), flush=True)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            if app:
                try:
                    save("final-ui.json", ui("snapshot"))
                except Exception as exc:
                    report["captureError"] = str(exc)
                try:
                    process.run(
                        ["/usr/sbin/screencapture", "-x", str(EVIDENCE / "desktop.png")], timeout=15
                    )
                except Exception as exc:
                    report["screenshotError"] = str(exc)
                try:
                    app.terminate()
                    try:
                        app.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        app.kill()
                        app.wait(timeout=10)
                    report["exitCode"] = app.poll()
                except (OSError, subprocess.TimeoutExpired) as exc:
                    report["cleanupError"] = str(exc)
                    report["responseAsserted"] = False
            try:
                if raw_log.exists():
                    save("native.log", raw_log.read_text(errors="replace"))
                    raw_log.unlink()
            except OSError as exc:
                report["logError"] = str(exc)
                report["responseAsserted"] = False
            if policy_backup.exists():
                try:
                    process.run(
                        [
                            sys.executable,
                            str(policy_script),
                            "restore",
                            str(profile_path),
                            str(policy_backup),
                        ],
                        check=True,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    report["policyRestoreError"] = str(exc)
                    report["responseAsserted"] = False
            if task:
                report["passed"] = report["responseAsserted"]
                try:
                    tasks.capture_sessions(sys.modules[__name__], task)
                except OSError as exc:
                    report["sessionCaptureError"] = str(exc)
            save("result.json", json.dumps(report, indent=2))
            print(
                "Cowork inference passed"
                if report["responseAsserted"]
                else "Cowork probe failed; see evidence"
            )
        finally:
            EVIDENCE = baseline_evidence
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
    return 0 if report["responseAsserted"] else 1


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), sys.argv[2] if len(sys.argv) > 2 else "inference"))
