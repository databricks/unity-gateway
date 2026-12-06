import base64
import hashlib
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
# A guest connection timeout can make Desktop reinstall the workspace and quit.
VM_LOG = Path("Library/Logs/Claude-3p/cowork_vm_node.log")
VM_RESTART_MARKER = "[VM:start] Auto-reinstalling workspace after startup failure"
VM_RESTART_GRACE_SECONDS = 120
VM_LOG_MAX_BYTES = 4 * 1024 * 1024
VM_LOG_EVENT_LIMIT = 64
VM_STARTUP_TIMEOUT_SECONDS = 300
ROUTING_BOOTSTRAP_ENV = "UG_COWORK_ROUTING_BOOTSTRAP"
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


def vm_restarts():
    try:
        return (Path.home() / VM_LOG).read_text(errors="replace").count(VM_RESTART_MARKER)
    except OSError:
        return 0


def vm_log_prefix_hash(data):
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def vm_log_checkpoint(log):
    try:
        with log.open("rb") as source:
            data = source.read(VM_LOG_MAX_BYTES + 1)
    except FileNotFoundError:
        return {"status": "missing_at_checkpoint", "offset": 0, "prefixHash": ""}
    except OSError:
        return {"status": "unreadable_at_checkpoint", "offset": 0, "prefixHash": ""}
    if len(data) > VM_LOG_MAX_BYTES:
        return {"status": "too_large_at_checkpoint", "offset": 0, "prefixHash": ""}
    return {
        "status": "checkpointed",
        "offset": len(data),
        "prefixHash": vm_log_prefix_hash(data),
    }


def vm_event_summary(log, checkpoint):
    if checkpoint is None:
        return {
            "status": "not_checkpointed",
            "events": [],
            "note": "No launch checkpoint exists; VM startup timing is unknown.",
        }
    if checkpoint["status"] not in {"checkpointed", "missing_at_checkpoint"}:
        return {
            "status": checkpoint["status"],
            "events": [],
            "note": "The VM log could not be checkpointed within the bounded read.",
        }
    try:
        with log.open("rb") as source:
            data = source.read(VM_LOG_MAX_BYTES + 1)
    except FileNotFoundError:
        return {
            "status": "missing",
            "events": [],
            "note": "No VM log was available; startup may not have begun or the log may be unavailable.",
        }
    except OSError:
        return {"status": "unreadable", "events": [], "note": "The VM log could not be read."}
    if len(data) > VM_LOG_MAX_BYTES:
        return {"status": "too_large", "events": [], "note": "The VM log exceeded the read limit."}
    offset = checkpoint["offset"]
    if checkpoint["status"] == "checkpointed" and (
        offset > len(data) or vm_log_prefix_hash(data[:offset]) != checkpoint["prefixHash"]
    ):
        return {
            "status": "rotated",
            "events": [],
            "note": "The log prefix changed; this timeline cannot be attributed to the probe.",
        }
    suffix = data[offset:]
    markers = (
        ("[VM:start] Beginning startup", "vm_start_beginning"),
        ("[VM:steps] download_and_sdk_prepare started", "download_and_sdk_prepare_started"),
        ("[VM:steps] download_and_sdk_prepare completed", "download_and_sdk_prepare_completed"),
        ("[downloadVM] Dropping stale rootfs.img cache (no origin)", "rootfs_stale_cache_dropped"),
        (
            "[warm] No warm file found for rootfs.img at current version",
            "rootfs_warm_cache_missing",
        ),
        ("[cache] No cached compressed file for rootfs.img", "rootfs_compressed_cache_missing"),
        ("rootfs.img not found, downloading...", "rootfs_download_started"),
        ("[cache] Decompressing rootfs.img", "rootfs_decompress_started"),
        ("rootfs.img checksum validated", "rootfs_checksum_validated"),
        ("rootfs.img decompression from cache completed", "rootfs_decompress_completed"),
        ("[VM:steps] load_swift_api started", "load_swift_api_started"),
        ("[VM:steps] load_swift_api completed", "load_swift_api_completed"),
        ("[VM:steps] stop_existing_vm started", "stop_existing_vm_started"),
        ("[VM:steps] stop_existing_vm completed", "stop_existing_vm_completed"),
        ("[VM:steps] create_vm_config started", "create_vm_config_started"),
        ("[VM:steps] create_vm_config completed", "create_vm_config_completed"),
        ("[VM:steps] create_network started", "create_network_started"),
        ("[VM:steps] create_network completed", "create_network_completed"),
        ("[VM:steps] vm_boot started", "vm_boot_started"),
        ("[VM:steps] vm_boot completed", "vm_boot_completed"),
        ("[VM:steps] guest_vsock_connect started", "guest_vsock_connect_started"),
        ("[VM:steps] guest_vsock_connect completed", "guest_vsock_connect_completed"),
        ("[VM:steps] guest_ready started", "guest_ready_started"),
        ("[VM:steps] guest_ready completed", "guest_ready_completed"),
        ("Still waiting for guest connection...", "guest_connection_wait"),
        ("Connection timeout after 60s", "guest_vsock_timeout"),
        ("[VM:start] Startup complete", "startup_complete"),
        ("[VM:start] Startup failed", "startup_failed"),
        (VM_RESTART_MARKER, "auto_reinstall"),
        ("[startVM] VM already connected", "already_connected"),
        ("[VM:shutdown] App quit, stopping VM", "shutdown_started"),
    )
    events = []
    for line in suffix.decode("utf-8", errors="replace").splitlines():
        try:
            datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        message = line[20:]
        event = next((name for marker, name in markers if marker in message), None)
        if event is None and "hvc0" in message and "attach" in message.lower():
            event = "hvc0_attached"
        elif event is None and "hvc1" in message and "attach" in message.lower():
            event = "hvc1_attached"
        if event:
            events.append({"at": line[:19], "event": event})
    event_types = list(dict.fromkeys(event["event"] for event in events))
    truncated = len(events) > VM_LOG_EVENT_LIMIT
    if truncated:
        half = VM_LOG_EVENT_LIMIT // 2
        events = [*events[:half], *events[-half:]]
    result = {
        "status": "available",
        "events": events,
        "eventTypes": event_types,
        "truncated": truncated,
    }
    if not events:
        result["note"] = (
            "No allowlisted VM marker was observed; this does not prove startup did not begin."
        )
    return result


def wait_for_vm_startup(log, checkpoint, app, report, phase, timeout=VM_STARTUP_TIMEOUT_SECONDS):
    """Require full VM startup evidence from the current Desktop launch."""
    started = time.monotonic()
    deadline = started + timeout
    observation = {}
    phases = report.setdefault("vmStartupPhases", {})
    phases[phase] = observation
    while True:
        summary = vm_event_summary(log, checkpoint)
        observation.update(
            at=datetime.now(UTC).isoformat(),
            elapsedSeconds=round(time.monotonic() - started, 1),
            timeline=summary,
            appExitCode=app.poll(),
        )
        events = set(summary.get("eventTypes", []))
        observation["startupState"] = (
            "ready"
            if "startup_complete" in events
            else "starting"
            if events & {"vm_start_beginning", "download_and_sdk_prepare_started"}
            else "not_observed"
        )
        save("vm-startup.json", json.dumps(phases, indent=2))
        if events & {"guest_vsock_timeout", "startup_failed", "auto_reinstall", "shutdown_started"}:
            raise RuntimeError(f"VM startup failed during {phase}; see vm-startup.json")
        if observation["appExitCode"] is not None:
            raise RuntimeError(f"Desktop exited before {phase}")
        if summary["status"] not in {"available", "missing"}:
            raise RuntimeError(
                f"VM startup evidence is incomplete during {phase}; see vm-startup.json"
            )
        if "startup_complete" in events:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"VM startup did not complete during {phase} within {timeout}s; see vm-startup.json"
            )
        time.sleep(1)


def vm_startup_cleanup_error(summary):
    if summary["status"] != "available":
        return "Full VM startup timeline was incomplete through Desktop shutdown"
    events = summary["eventTypes"]
    failures = {"guest_vsock_timeout", "startup_failed", "auto_reinstall"}
    if failures & set(events):
        return "VM startup failed before Desktop shutdown"
    try:
        startup = events.index("startup_complete")
        shutdown = events.index("shutdown_started")
    except ValueError:
        return "Full VM startup and intentional shutdown were not both recorded"
    if startup > shutdown:
        return "Full VM startup was not recorded before intentional shutdown"
    return None


# Probe-wide, so a restart that starts between two waits still extends the next one.
handled_vm_restarts = vm_restarts()


def wait_for(label, timeout=60, require_all=False, enabled=False, role=None):
    global handled_vm_restarts
    started = time.monotonic()
    deadline = started + timeout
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
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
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
                deadline = extended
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
    deadline = time.monotonic() + timeout
    snapshot = ""
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            snapshot = ui("snapshot", timeout=min(45, remaining))
            if option := model_option_label(snapshot, label):
                return option
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            snapshot = str(exc)
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    save("last-ui.json", snapshot)
    raise RuntimeError(f"Timed out waiting for model option {label}")


def wait_for_followup_prompt(*, task_page=None):
    label = "Write your prompt to Claude"
    deadline = time.monotonic() + 60
    busy_started = None
    busy_elapsed = 0.0
    busy_snapshot = last = ""
    next_busy_log = 0.0
    while True:
        now = time.monotonic()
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
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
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


def stop_app(app):
    app.terminate()
    try:
        app.wait(timeout=10)
    except subprocess.TimeoutExpired:
        app.kill()
        app.wait(timeout=10)
    return app.poll()


def stop_desktop_processes():
    pattern = r"^/Applications/Claude[.]app/Contents/"
    for sig in ("TERM", "KILL"):
        result = process.run(
            ["/usr/bin/pkill", f"-{sig}", "-f", pattern], capture_output=True, timeout=10
        )
        if result.returncode not in (0, 1):
            raise RuntimeError("Could not stop Claude Desktop processes")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = process.run(["/usr/bin/pgrep", "-f", pattern], capture_output=True, timeout=10)
            if result.returncode == 1:
                return
            if result.returncode != 0:
                raise RuntimeError("Could not inspect Claude Desktop processes")
            time.sleep(0.2)
    raise RuntimeError("Claude Desktop processes did not exit")


def main(private, capability="inference", shared_app=None, mcp_state=None):
    global EVIDENCE
    if sys.platform != "darwin" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Use a disposable macOS GitHub Actions runner")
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
    routing_bootstrap = (
        capability == "inference" and os.environ.get(ROUTING_BOOTSTRAP_ENV) == "true"
    )
    startup_gate_passed = False
    app = shared_app[0] if shared_app else None
    task = None
    policy_backup = TEMP / "cowork-desktop-policy.backup"
    profile_path = Path.home() / DESKTOP_PROFILE
    policy_script = Path(__file__).parents[1] / "desktop-policy.py"
    raw_log = private / "native.log"
    native_log_offset = int((private / "native-offset.txt").read_text()) if app is not None else 0
    vm_log = Path.home() / VM_LOG
    vm_checkpoint = None
    handlers = {sig: signal.signal(sig, stop_probe) for sig in (signal.SIGTERM, signal.SIGALRM)}
    signal.alarm(PROBE_TIMEOUT_SECONDS)
    try:
        if capability == "inference":
            model_label = configure()
            print("UG gateway profile configured", flush=True)
            if mcp_state is not None:
                import tasks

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
                desktop_log = Path.home() / "Library/Logs/Claude-3p/main.log"
                mcp_state["checkpoint"] = tasks.log_checkpoint(desktop_log)
        else:
            import tasks

            model_label = json.loads((baseline_evidence / "configuration.json").read_text())[
                "label"
            ]
            if capability.startswith("routing-"):
                model_label = configured_model_label(json.loads(profile_path.read_text()))
            if capability == "mcp" and mcp_state is None:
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
            save("task.json", json.dumps(task, indent=2))
            report.update(capability=capability, passed=False, submitted=False)
        if capability == "mcp":
            desktop_log = Path.home() / "Library/Logs/Claude-3p/main.log"
            log_offset, log_prefix = (
                mcp_state["checkpoint"]
                if mcp_state is not None
                else tasks.log_checkpoint(desktop_log)
            )
        if app is None:
            if routing_bootstrap or capability in {"routing-on", "routing-off"}:
                vm_checkpoint = vm_log_checkpoint(vm_log)
            with os.fdopen(
                os.open(raw_log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
            ) as log:
                app = process.popen(
                    [
                        "/Applications/Claude.app/Contents/MacOS/Claude",
                        "--force-renderer-accessibility",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                )
        if capability == "inference":
            snapshot = wait_for(("Get started", "Continue"), timeout=60)
            save("initial-ui.json", snapshot)
            if matches_labels(snapshot, "Get started"):
                ui("click", "Get started")
            wait_for("Continue")
            ui("click", "Continue")
            print("Gateway onboarding accepted", flush=True)
            snapshot = open_cowork()
        else:
            if capability == "mcp":
                deadline = time.monotonic() + 300
                tasks.wait_for_connector(desktop_log, log_offset, log_prefix, deadline)
            snapshot = tasks.new_task(sys.modules[__name__])
        report["coworkActivated"] = True
        print("Cowork task screen ready", flush=True)
        save("cowork-ui.json", snapshot)
        report["initialModel"] = select_model(snapshot, model_label)
        print("Cowork model selected", flush=True)
        if task:
            tasks.run_task(
                sys.modules[__name__], task, report, deadline if capability == "mcp" else None
            )
            if capability in {"routing-on", "routing-off"}:
                if not report.get("responseAsserted"):
                    raise RuntimeError("Routing task did not succeed before VM startup check")
                wait_for_vm_startup(
                    vm_log, vm_checkpoint, app, report, "startup-after-routing-task"
                )
            if capability == "routing-on":
                tasks.run_session_toggles(sys.modules[__name__], task, report)
        else:
            wait_for(NEW_TASK_PAGE, role="AXWebArea")
            ui("type", "Write your prompt to Claude", PROMPT)
            ui("click", "Start task")
            print("Start task requested", flush=True)
            snapshot = wait_for(
                ("Claude responded: 48213", "Claude finished the response"),
                timeout=240,
                require_all=True,
            )
            save("response-ui.json", snapshot)
            report.update(responseAsserted=True, responseFinished=True, expectedResponse="48213")
            if routing_bootstrap:
                wait_for_vm_startup(vm_log, vm_checkpoint, app, report, "startup-before-stop")
                startup_gate_passed = True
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
                if routing_bootstrap and startup_gate_passed:
                    try:
                        wait_for_vm_startup(
                            vm_log,
                            vm_checkpoint,
                            app,
                            report,
                            "startup-before-stop-recheck",
                            timeout=0,
                        )
                    except (OSError, RuntimeError) as exc:
                        report["vmStartupRecheckError"] = str(exc)
                        report["responseAsserted"] = False
                if (
                    shared_app is not None
                    and capability == "inference"
                    and report["responseAsserted"]
                ):
                    shared_app.append(app)
                else:
                    try:
                        report["exitCode"] = stop_app(app)
                        if policy_backup.exists():
                            stop_desktop_processes()
                    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                        report["cleanupError"] = str(exc)
                        report["responseAsserted"] = False
                    if shared_app:
                        shared_app.clear()
                if routing_bootstrap:
                    summary = vm_event_summary(vm_log, vm_checkpoint)
                    report["vmStartupAfterCleanup"] = summary
                    try:
                        save("vm-startup-after-cleanup.json", json.dumps(summary, indent=2))
                    except OSError as exc:
                        report["vmStartupEvidenceError"] = str(exc)
                        report["responseAsserted"] = False
                    if error := vm_startup_cleanup_error(summary):
                        report["vmStartupCleanupError"] = error
                        report["responseAsserted"] = False
            try:
                if raw_log.exists():
                    save(
                        "native.log",
                        raw_log.read_bytes()[native_log_offset:].decode("utf-8", errors="replace"),
                    )
                    if not shared_app:
                        raw_log.unlink()
            except OSError as exc:
                report["logError"] = str(exc)
                report["responseAsserted"] = False
            if capability == "inference" and shared_app and not report["responseAsserted"]:
                try:
                    report["exitCode"] = stop_app(shared_app[0])
                    if policy_backup.exists():
                        stop_desktop_processes()
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    report["cleanupError"] = str(exc)
                shared_app.clear()
            if policy_backup.exists() and "cleanupError" in report:
                report["policyRestoreError"] = "Desktop may still be running; backup retained"
            elif policy_backup.exists() and not (
                capability == "inference" and shared_app and report["responseAsserted"]
            ):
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
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    report["policyRestoreError"] = str(exc)
                    report["responseAsserted"] = False
            if task:
                report["passed"] = report["responseAsserted"]
                try:
                    tasks.capture_sessions(sys.modules[__name__], task)
                except OSError as exc:
                    report["sessionCaptureError"] = str(exc)
            save("result.json", json.dumps(report, indent=2))
            if capability == "inference" and shared_app and report["responseAsserted"]:
                (private / "native-offset.txt").write_text(str(raw_log.stat().st_size))
            if report["responseAsserted"]:
                message = (
                    f"Cowork {capability} passed"
                    if shared_app is not None
                    else "Cowork inference passed"
                )
            else:
                message = "Cowork probe failed; see evidence"
            print(message, flush=True)
        finally:
            EVIDENCE = baseline_evidence
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
    return 0 if report["responseAsserted"] else 1


def run_inference_task(private, capability):
    shared_app = []
    mcp_state = {} if capability == "mcp" else None
    try:
        result = main(private, "inference", shared_app, mcp_state)
        if result:
            return result
        main(private, capability, shared_app, mcp_state)
        report = json.loads((BASE_EVIDENCE / capability / "result.json").read_text())
        # The capability result is asserted separately; unsafe teardown must block later checks.
        return int(any(key in report for key in ("cleanupError", "logError", "policyRestoreError")))
    finally:
        if shared_app:
            pending = sys.exception()
            errors = []
            try:
                stop_app(shared_app[0])
            except (OSError, subprocess.TimeoutExpired) as exc:
                errors.append(str(exc))
            backup = TEMP / "cowork-desktop-policy.backup"
            if backup.exists() and not errors:
                try:
                    stop_desktop_processes()
                    process.run(
                        [
                            sys.executable,
                            str(Path(__file__).parents[1] / "desktop-policy.py"),
                            "restore",
                            str(Path.home() / DESKTOP_PROFILE),
                            str(backup),
                        ],
                        check=True,
                    )
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    errors.append(str(exc))
            if errors:
                message = redact("Cowork cleanup failed: " + "; ".join(errors))
                if pending is None:
                    raise RuntimeError(message)
                print(message, file=sys.stderr, flush=True)


if __name__ == "__main__":
    private = Path(sys.argv[1])
    capability = sys.argv[2] if len(sys.argv) > 2 else "inference"
    if capability in {"inference-file", "inference-mcp"}:
        result = run_inference_task(private, capability.removeprefix("inference-"))
    else:
        result = main(private, capability)
    sys.exit(result)
