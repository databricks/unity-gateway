import base64
import hashlib
import json
import os
import runpy
import signal
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from controls import (
    NEW_TASK_PAGE,
    claude_unavailable_details,
    first_label_with_prefix,
    matches_labels,
    model_option_label,
)
from desktop_session import DesktopExited, DesktopSession
from diagnostics import ProbeStopped, capture_connector_trace_safely, record_prompt_failure, redact
from terminal import PROBE_TIMEOUT_SECONDS, VM_STARTUP_TIMEOUT_SECONDS, VM_WARMUP_TIMEOUT_SECONDS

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
VM_STARTUP_ATTEMPTS = 5
VM_WARMUP_PROMPT = "Reply with only READY. Do not use tools or subagents."
CONNECTOR_READY_TIMEOUT_SECONDS = 300
STARTUP_DEADLINE = None
ROUTING_BOOTSTRAP_ENV = "UG_COWORK_ROUTING_BOOTSTRAP"
PROMPT = (
    "Reply with only the digits for forty-eight thousand two hundred thirteen. Do not use tools."
)
TEMP = Path(os.environ["RUNNER_TEMP"])
BASE_EVIDENCE = TEMP / "macos-cowork-evidence"
EVIDENCE = BASE_EVIDENCE


class SetupReadinessError(RuntimeError):
    pass


class DesktopHealthError(RuntimeError):
    pass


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
    if STARTUP_DEADLINE is not None:
        timeout = min(timeout, STARTUP_DEADLINE - time.monotonic())
        if timeout <= 0:
            raise SetupReadinessError("Desktop setup deadline expired")
    try:
        result = process.run(
            [str(TEMP / "desktop-ui"), *args],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        if STARTUP_DEADLINE is not None and args[0] != "snapshot":
            raise SetupReadinessError("Desktop setup Accessibility call timed out") from None
        raise
    if result.returncode:
        error = result.stderr.strip()
        if args[:2] == ("type", "Write your prompt to Claude") and error == (
            "Control unavailable: Write your prompt to Claude"
        ):
            try:
                capability = (
                    "inference"
                    if EVIDENCE == BASE_EVIDENCE
                    else EVIDENCE.name
                    if EVIDENCE.parent == BASE_EVIDENCE
                    else None
                )
                record_prompt_failure(result.stdout, EVIDENCE, BASE_EVIDENCE, capability)
            except ProbeStopped:
                raise
            except Exception:
                pass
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
        if args != ("click", "Show sidebar") or error not in {
            "AXPress failed for Show sidebar: -25202",
            "Control disabled: Show sidebar",
        }:
            raise RuntimeError(error)
        # Expansion can disable or invalidate the old toggle before the native call returns.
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
            raise DesktopHealthError(f"VM startup failed during {phase}; see vm-startup.json")
        if observation["appExitCode"] is not None:
            raise DesktopHealthError(f"Desktop exited before {phase}")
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
    if STARTUP_DEADLINE is not None:
        deadline = min(deadline, STARTUP_DEADLINE)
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
        except RuntimeError as exc:
            if STARTUP_DEADLINE is not None and claude_unavailable_details(str(exc)) is None:
                raise
            last = str(exc)
        except subprocess.TimeoutExpired:
            last = "Accessibility snapshot timed out"
        count = vm_restarts()
        restarted = count > handled_vm_restarts
        # A rotated log lowers the count; rebase so the next marker still registers.
        handled_vm_restarts = count
        if restarted:
            grace = VM_RESTART_GRACE_SECONDS
            # One grace period per wait, even if Desktop keeps failing VM startup.
            extended = min(time.monotonic() + grace, started + timeout + grace)
            if STARTUP_DEADLINE is not None:
                extended = min(extended, STARTUP_DEADLINE)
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
    raise SetupReadinessError(f"Timed out waiting for {label}")


def open_cowork():
    navigation_labels = ("Cowork", "Scheduled")
    entry_labels = ("Get started", "Continue", "Show sidebar", *navigation_labels)
    startup_ui_deadline = time.monotonic() + 120
    navigation = wait_for(entry_labels, enabled=True)
    save("initial-ui.json", navigation)
    while not matches_labels(navigation, navigation_labels, enabled=True):
        label = next(
            value for value in entry_labels if matches_labels(navigation, value, enabled=True)
        )
        try:
            ui("click", label, wait_until_enabled=False)
        except RuntimeError as exc:
            if label != "Show sidebar" or str(exc) != "Control unavailable: Show sidebar":
                raise
        navigation = wait_for(
            tuple(value for value in entry_labels if value != label),
            timeout=max(0, min(60, startup_ui_deadline - time.monotonic())),
            enabled=True,
        )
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


def save_pat_diagnostics(stderr, status):
    events = []
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    for line in (stderr or "").splitlines():
        if not line.startswith("desktop-pat-create "):
            continue
        try:
            event = json.loads(line.removeprefix("desktop-pat-create "))
        except ValueError:
            continue
        if (
            not isinstance(event, dict)
            or not isinstance(event.get("phase"), str)
            or event["phase"]
            not in {
                "attempt",
                "bearer_lookup",
                "http_request",
                "response_body",
                "failed",
                "persist",
            }
        ):
            continue
        safe = {"phase": event["phase"]}
        for key in ("elapsedSeconds", "attempt"):
            value = event.get(key)
            if type(value) in (int, float) and 0 <= value <= 3600:
                safe[key] = value
        if event.get("errorType") in {
            "URLError",
            "HTTPError",
            "TimeoutError",
            "OSError",
            "IncompleteRead",
            "JSONDecodeError",
        }:
            safe["errorType"] = event["errorType"]
        events.append(safe)
    save("desktop-pat-create.json", json.dumps({"status": status, "events": events[-32:]}))


def configure():
    workspace = os.environ.get("UCODE_TEST_WORKSPACE", "")
    if not workspace or not os.environ.get("DATABRICKS_BEARER"):
        raise RuntimeError("Existing CI workspace and bearer are required")
    if RELAY and not (PROVIDER and os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()):
        raise RuntimeError("A relay test requires a provider service and CLAUDE_CODE_OAUTH_TOKEN")
    config = Path.home() / ".databrickscfg"
    # Desktop gives connectors a near-empty environment, so MCP lanes use a PAT profile on disk.
    if MCP_SERVICE:
        try:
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
                timeout=120,
            )
        except subprocess.TimeoutExpired as exc:
            save_pat_diagnostics(exc.stderr, "timeout")
            raise RuntimeError(
                "Desktop PAT creation timed out; token creation outcome is unknown"
            ) from None
        save_pat_diagnostics(minted.stderr, "failed" if minted.returncode else "returned")
        if minted.returncode or not minted.stdout.strip():
            raise RuntimeError("Could not mint the Desktop PAT; see desktop-pat-create.json")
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


def open_task_screen(capability):
    if capability != "inference":
        if capability == "mcp":
            return open_cowork()
        import tasks

        return tasks.new_task(sys.modules[__name__])
    return open_cowork()


def task_work_is_idle(report):
    phases = report.get("togglePhases") or []
    if phases:
        phase = phases[-1]
        return (
            phase.get("taskFinished") is True
            and "pendingWork" in phase
            and phase["pendingWork"] is None
        )
    return report.get("taskFinished") is True


def prepare_shared_routing(raw_log):
    with os.fdopen(os.open(raw_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as log:
        app = process.popen(
            ["/Applications/Claude.app/Contents/MacOS/Claude", "--force-renderer-accessibility"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
        )
        try:
            save("routing-bootstrap-ui.json", open_cowork())
            result = process.run(
                [str(Path(sys.executable).parent / "ug"), "cowork-smart-routing", "on"],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=180,
            )
            save("routing-bootstrap-configure.txt", result.stdout + result.stderr)
            if result.returncode:
                raise RuntimeError("Could not prepare the shared Desktop routing plugin")
        finally:
            stop_app(app)
            stop_desktop_processes()


def main(private, capability="inference", shared_app=None, mcp_state=None, vm_state=None):
    global EVIDENCE, STARTUP_DEADLINE
    if sys.platform != "darwin" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Use a disposable macOS GitHub Actions runner")
    started_ms = int(datetime.now(UTC).timestamp() * 1000)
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
    routing_bootstrap = os.environ.get(ROUTING_BOOTSTRAP_ENV) == "true" and (
        (capability == "inference" and shared_app is None)
        or (capability == "file" and vm_state is not None)
    )
    startup_gate_passed = False
    app = shared_app[0] if shared_app else None
    runtime = DesktopSession(TEMP) if os.environ.get("UG_COWORK_REUSE_DESKTOP") == "true" else None
    retained = False
    retain_completed_failure = False
    shutdown_confirmed = False
    handoff_failed = False
    session_state_invalidated = False
    task = None
    policy_backup = TEMP / "cowork-desktop-policy.backup"
    profile_path = Path.home() / DESKTOP_PROFILE
    policy_script = Path(__file__).parents[1] / "desktop-policy.py"
    desktop_log = Path.home() / "Library/Logs/Claude-3p/main.log"
    raw_log = runtime.log_path if runtime else private / "native.log"
    native_log_offset = int((private / "native-offset.txt").read_text()) if app is not None else 0
    if runtime:
        native_log_offset = raw_log.stat().st_size if raw_log.exists() else 0
    vm_log = Path.home() / VM_LOG
    vm_checkpoint = vm_state.get("checkpoint") if vm_state is not None else None
    if MCP_SERVICE and mcp_state is None:
        mcp_state = {}
    backend_sampler = None
    handlers = {sig: signal.signal(sig, stop_probe) for sig in (signal.SIGTERM, signal.SIGALRM)}
    signal.alarm(PROBE_TIMEOUT_SECONDS)
    try:
        saved_session_discarded = False
        if runtime:
            try:
                saved = runtime.load()
            except ProbeStopped:
                raise
            except (
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                KeyError,
                RecursionError,
                subprocess.SubprocessError,
            ) as exc:
                report["savedSessionRecovery"] = {"error": str(exc)}
                stop_desktop_processes()
                runtime.clear()
                app = None
                if shared_app is not None:
                    shared_app.clear()
                saved_session_discarded = True
                saved = None
            if saved:
                saved_app, saved_checkpoint, saved_mcp_state = saved
                mcp_checkpoint = (
                    saved_mcp_state.get("checkpoint") if isinstance(saved_mcp_state, dict) else None
                )
                valid_mcp_checkpoint = (
                    isinstance(mcp_checkpoint, (tuple, list))
                    and len(mcp_checkpoint) == 2
                    and type(mcp_checkpoint[0]) is int
                    and mcp_checkpoint[0] >= 0
                    and isinstance(mcp_checkpoint[1], str)
                )
                if MCP_SERVICE and (not valid_mcp_checkpoint or not policy_backup.exists()):
                    report["savedSessionRecovery"] = {
                        "error": (
                            "Shared Desktop has no current-launch MCP checkpoint or MCP policy backup"
                        )
                    }
                    stop_app(saved_app)
                    stop_desktop_processes()
                    runtime.clear()
                    app = None
                    if shared_app is not None:
                        shared_app.clear()
                    saved_session_discarded = True
                    saved = None
                else:
                    runtime.clear()
                    vm_checkpoint = saved_checkpoint
                    mcp_state = saved_mcp_state
                    if mcp_state is None and MCP_SERVICE:
                        mcp_state = {}
                if saved:
                    if app is None:
                        app = saved_app
                    try:
                        wait_for_vm_startup(
                            vm_log, vm_checkpoint, app, report, "startup-before-check", timeout=0
                        )
                    except ProbeStopped:
                        raise
                    except (OSError, RuntimeError) as exc:
                        report["savedSessionRecovery"] = {"error": str(exc)}
                        stop_app(saved_app)
                        stop_desktop_processes()
                        runtime.clear()
                        app = None
                        if shared_app is not None:
                            shared_app.clear()
                        saved_session_discarded = True
                        vm_checkpoint = None
                        saved = None
                        # The saved Desktop is replaced by a fresh launch; its trace
                        # window must not leak into the replacement launch.
                        mcp_state = {} if MCP_SERVICE else None
            elif capability != "inference" and not saved_session_discarded:
                stop_desktop_processes()
        if capability == "inference":
            import tasks

            model_label = configure()
            print("UG gateway profile configured", flush=True)
            if mcp_state is not None:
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
        else:
            import tasks

            model_label = json.loads((baseline_evidence / "configuration.json").read_text())[
                "label"
            ]
            if capability.startswith("routing-"):
                model_label = configured_model_label(json.loads(profile_path.read_text()))
            if (capability == "mcp" or MCP_SERVICE) and (not policy_backup.exists() or app is None):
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
            if capability != "mcp":
                task = tasks.prepare_task(capability, sys.modules[__name__])
                save("task.json", json.dumps(task, indent=2))
            report.update(capability=capability, passed=False, submitted=False)
        if mcp_state is not None:
            # Desktop parks the managed connector during the launching step, before
            # any mcp step starts, so the trace window must cover the whole shared
            # Desktop launch, not just the current step.
            started_ms = mcp_state.setdefault("traceStartedMs", started_ms)
        if capability == "mcp":
            log_offset, log_prefix = (
                mcp_state["checkpoint"]
                if isinstance(mcp_state, dict) and "checkpoint" in mcp_state
                else tasks.log_checkpoint(desktop_log)
            )
        if (
            runtime
            and capability == "inference"
            and os.environ.get(ROUTING_BOOTSTRAP_ENV) == "true"
            and app is None
        ):
            # Desktop loads its command catalog at startup, before the first task.
            prepare_shared_routing(raw_log)
        owns_launch = app is None
        startup_deadline = time.monotonic() + VM_STARTUP_TIMEOUT_SECONDS
        STARTUP_DEADLINE = startup_deadline
        ui_recoveries = 0
        for attempt in range(1, VM_STARTUP_ATTEMPTS + 1):
            STARTUP_DEADLINE = startup_deadline
            if owns_launch and time.monotonic() >= startup_deadline:
                raise RuntimeError("Cowork VM startup budget expired before launch")
            if owns_launch:
                if backend_sampler is not None:
                    backend_sampler.stop()
                    backend_sampler = None
                if isinstance(mcp_state, dict):
                    mcp_state.pop("earlyBackendReuse", None)
                login_candidate = None
                # Warm before each launch attempt so backend startup does not race the
                # VM boot; a cold backend is what parks Desktop's connector.
                if MCP_SERVICE:
                    warmup, login_candidate = tasks.warm_shared_backend(
                        EVIDENCE, Path.home() / DESKTOP_PROFILE, tasks.FIXTURE["mcpServer"]
                    )
                    if isinstance(mcp_state, dict):
                        mcp_state["warmBackends"] = {
                            environment: variant["backend"]
                            for environment in ("fullEnvironment", "defaultEnvironment")
                            if isinstance(variant := warmup.get(environment), dict)
                            and variant.get("initialized") is True
                            and isinstance(variant.get("backend"), dict)
                        }
                vm_checkpoint = vm_log_checkpoint(vm_log)
                if vm_state is not None:
                    vm_state["checkpoint"] = vm_checkpoint
                if capability == "mcp" or mcp_state is not None:
                    log_offset, log_prefix = tasks.log_checkpoint(desktop_log)
                    if mcp_state is not None:
                        mcp_state["checkpoint"] = (log_offset, log_prefix)
                shutdown_confirmed = False
                flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | (os.O_EXCL if attempt == 1 and runtime is None else os.O_APPEND)
                )
                with os.fdopen(os.open(raw_log, flags, 0o600), "a") as log:
                    app = process.popen(
                        [
                            "/Applications/Claude.app/Contents/MacOS/Claude",
                            "--force-renderer-accessibility",
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=log,
                        **({"start_new_session": True} if runtime else {}),
                    )
                if (
                    isinstance(mcp_state, dict)
                    and mcp_state.get("warmBackends")
                    and type(getattr(app, "pid", None)) is int
                ):
                    try:
                        backend_sampler = tasks.StartupBackendSampler(
                            app.pid,
                            str(Path.home()),
                            mcp_state["warmBackends"],
                            references=tasks.profile_environment_candidates(
                                Path.home() / DESKTOP_PROFILE,
                                tasks.FIXTURE["mcpServer"],
                                os.environ,
                                default_path=login_candidate,
                                include_default=login_candidate is not None,
                            ),
                            warmup_cwd=tasks.diagnostic_current_cwd(),
                            login_path=login_candidate,
                        )
                    except RuntimeError:
                        mcp_state["earlyBackendReuse"] = {"status": "unavailable"}
            try:
                snapshot = (
                    None
                    if capability == "mcp" and not owns_launch
                    else open_task_screen(capability)
                )
                if owns_launch:
                    select_model(snapshot, model_label)
                    wait_for(NEW_TASK_PAGE, role="AXWebArea")
                    ui("type", "Write your prompt to Claude", VM_WARMUP_PROMPT)
                    ui("click", "Start task")
                    print("Cowork VM warm-up requested", flush=True)
                wait_for_vm_startup(
                    vm_log,
                    vm_checkpoint,
                    app,
                    report,
                    f"startup-before-task-{attempt}",
                    timeout=max(0, startup_deadline - time.monotonic()) if owns_launch else 0,
                )
                if owns_launch:
                    if time.monotonic() >= startup_deadline:
                        raise RuntimeError("Cowork VM startup budget expired before readiness")
                    import tasks

                    STARTUP_DEADLINE = min(
                        time.monotonic() + VM_WARMUP_TIMEOUT_SECONDS,
                        startup_deadline + VM_WARMUP_TIMEOUT_SECONDS,
                    )
                    save(
                        "vm-warmup-ui.json",
                        wait_for("Claude finished the response", timeout=VM_WARMUP_TIMEOUT_SECONDS),
                    )
                    STARTUP_DEADLINE = None
                    if capability != "mcp":
                        snapshot = tasks.new_task(sys.modules[__name__])
                report["vmStartupAttempts"] = attempt if owns_launch else 0
                break
            except ProbeStopped:
                raise
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                summary = vm_event_summary(vm_log, vm_checkpoint)
                ui_failure = isinstance(exc, SetupReadinessError)
                retryable = summary.get("status") in {"available", "missing"} and (
                    (ui_failure and ui_recoveries < 2)
                    or bool(
                        set(summary.get("eventTypes", []))
                        & {"guest_vsock_timeout", "startup_failed", "auto_reinstall"}
                    )
                )
                report.setdefault("vmStartupFailures", []).append(
                    {
                        "attempt": attempt,
                        "error": str(exc),
                        "timeline": summary,
                        "retryable": retryable,
                        "category": "desktop_ui_not_ready" if ui_failure else "vm_startup",
                    }
                )
                save("vm-startup-failures.json", json.dumps(report["vmStartupFailures"], indent=2))
                if (
                    not owns_launch
                    or not retryable
                    or attempt == VM_STARTUP_ATTEMPTS
                    or time.monotonic() >= startup_deadline
                ):
                    raise
                save(f"startup-attempt-{attempt}.log", raw_log.read_text(errors="replace"))
                if ui_failure and (EVIDENCE / "last-ui.json").exists():
                    save(
                        f"startup-attempt-{attempt}-ui.json",
                        (EVIDENCE / "last-ui.json").read_text(),
                    )
                if ui_failure:
                    ui_recoveries += 1
                    stop_app(app)
                else:
                    try:
                        app.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        stop_app(app)
                stop_desktop_processes()
                app = None
                print(f"Cowork wait: retrying VM startup after attempt {attempt}", flush=True)
        STARTUP_DEADLINE = None
        if capability == "mcp":
            deadline = time.monotonic() + CONNECTOR_READY_TIMEOUT_SECONDS
            try:
                tasks.wait_for_connector(desktop_log, log_offset, log_prefix, deadline)
            except tasks.ConnectorTimeout:
                capture_connector_trace_safely(
                    Path.home() / ".ucode/mcp-proxy", EVIDENCE, started_ms, report
                )
                raise
            if backend_sampler is not None and isinstance(mcp_state, dict):
                mcp_state["earlyBackendReuse"] = backend_sampler.stop()
                backend_sampler = None
            early = (
                mcp_state.get("earlyBackendReuse", {"status": "unavailable"})
                if isinstance(mcp_state, dict)
                else {"status": "unavailable"}
            )
            if not isinstance(early, dict):
                early = {"status": "unavailable"}
            late = tasks.compare_backends(
                mcp_state.get("warmBackends", {}) if isinstance(mcp_state, dict) else {},
                tasks.connected_backends(getattr(app, "pid", None), str(Path.home())),
            )
            reuse = (
                early
                if early.get("status") == "matched"
                and early.get("desktopPid") == getattr(app, "pid", None)
                else late
            )
            report["mcpBackendReuse"] = reuse
            save("mcp-backend-reuse.json", json.dumps(reuse))
            save("mcp-backend-reuse-early.json", json.dumps(early))
            save("mcp-backend-reuse-late.json", json.dumps(late))
            wait_for_vm_startup(
                vm_log, vm_checkpoint, app, report, "startup-after-connector", timeout=0
            )
            task = tasks.prepare_task(capability, sys.modules[__name__])
            save("task.json", json.dumps(task, indent=2))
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
            if routing_bootstrap:
                if not report.get("responseAsserted"):
                    raise RuntimeError("File task did not succeed before VM startup check")
                wait_for_vm_startup(vm_log, vm_checkpoint, app, report, "startup-before-stop")
                startup_gate_passed = True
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
        retain_completed_failure = bool(runtime and task_work_is_idle(report))
        if retain_completed_failure:
            report["sessionRetainedAfterFailure"] = True
        elif runtime:
            runtime.clear()
        report["error"] = str(exc)
        report["responseAsserted"] = False
        print("Cowork probe error: " + redact(str(exc)), flush=True)
    finally:
        STARTUP_DEADLINE = None
        signal.alarm(0)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if backend_sampler is not None:
            early = backend_sampler.stop()
            if isinstance(mcp_state, dict):
                mcp_state["earlyBackendReuse"] = early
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
                if (
                    runtime
                    and ("error" not in report or retain_completed_failure)
                    and (task is None or task_work_is_idle(report))
                ):
                    try:
                        wait_for_vm_startup(
                            vm_log, vm_checkpoint, app, report, "startup-before-handoff", timeout=0
                        )
                        report["handoffId"] = uuid.uuid4().hex
                        runtime.last_check = {
                            "capability": capability,
                            "handoffId": report["handoffId"],
                            "failed": report["responseAsserted"] is False,
                            "idle": task is not None and task_work_is_idle(report),
                        }
                        runtime.save(app, vm_checkpoint, mcp_state)
                        retained = True
                    except (OSError, RuntimeError) as exc:
                        report["vmHandoffError"] = str(exc)
                        handoff_failed = True
                if routing_bootstrap and startup_gate_passed and not runtime:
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
                if retained:
                    if shared_app is not None and not shared_app:
                        shared_app.append(app)
                elif (
                    shared_app is not None
                    and capability == "inference"
                    and report["responseAsserted"]
                    and not handoff_failed
                ):
                    shared_app.append(app)
                else:
                    try:
                        report["exitCode"] = stop_app(app)
                        shutdown_confirmed = app.poll() is not None
                        if runtime or policy_backup.exists() or report.get("vmStartupFailures"):
                            shutdown_confirmed = False
                            stop_desktop_processes()
                            shutdown_confirmed = True
                    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                        report["cleanupError"] = str(exc)
                        report["responseAsserted"] = False
                    if shared_app:
                        shared_app.clear()
                    if runtime:
                        try:
                            runtime.clear()
                            session_state_invalidated = True
                        except OSError as exc:
                            report["sessionClearError"] = str(exc)
                            report["responseAsserted"] = False
            elif runtime and not retained:
                try:
                    stop_desktop_processes()
                    shutdown_confirmed = True
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    report["cleanupError"] = str(exc)
                    report["responseAsserted"] = False
            if handoff_failed:
                report["handoffCleanupComplete"] = shutdown_confirmed and session_state_invalidated
                if not report["handoffCleanupComplete"]:
                    report["responseAsserted"] = False
            if routing_bootstrap and not retained:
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
                    if not shared_app and not runtime:
                        raw_log.unlink()
            except OSError as exc:
                report["logError"] = str(exc)
                report["responseAsserted"] = False
            if (
                capability == "inference"
                and shared_app
                and not report["responseAsserted"]
                and not retained
            ):
                try:
                    report["exitCode"] = stop_app(shared_app[0])
                    if policy_backup.exists():
                        shutdown_confirmed = False
                        stop_desktop_processes()
                        shutdown_confirmed = True
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    shutdown_confirmed = False
                    report["cleanupError"] = str(exc)
                shared_app.clear()
            shared_session_retained = (
                capability == "inference" and shared_app and report["responseAsserted"]
            )
            # Keep the MCP policy active across replacements; workflow cleanup restores it.
            if (
                policy_backup.exists()
                and not runtime
                and not retained
                and not shared_session_retained
            ):
                if not shutdown_confirmed:
                    report["policyRestoreError"] = (
                        "Desktop shutdown could not be confirmed; backup retained"
                    )
                else:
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
    vm_state = {}
    try:
        result = main(private, "inference", shared_app, mcp_state, vm_state)
        if result:
            return result
        main(private, capability, shared_app, mcp_state, vm_state)
        report = json.loads((BASE_EVIDENCE / capability / "result.json").read_text())
        # A failed handoff is safe to discard only after shutdown and state invalidation.
        handoff_cleanup_incomplete = "vmHandoffError" in report and (
            not report["responseAsserted"] or report.get("handoffCleanupComplete") is not True
        )
        return int(
            any(
                key in report
                for key in (
                    "cleanupError",
                    "logError",
                    "policyRestoreError",
                    "sessionClearError",
                )
            )
            or bool(report.get("vmStartupFailures"))
            or handoff_cleanup_incomplete
            or (os.environ.get(ROUTING_BOOTSTRAP_ENV) == "true" and not report["responseAsserted"])
        )
    finally:
        if shared_app and os.environ.get("UG_COWORK_REUSE_DESKTOP") != "true":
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


def failed_quarantined_handoff(runtime):
    check = runtime.last_check
    if not check or check["failed"] is not True or check["idle"] is not True:
        return False
    decisions = json.loads(os.environ.get("UG_COWORK_FAILED_QUARANTINED_CHECKS", "{}"))
    if not isinstance(decisions, dict) or decisions.get(check["capability"]) is not True:
        return False
    result = json.loads((BASE_EVIDENCE / check["capability"] / "result.json").read_text())
    return (
        result.get("handoffId") == check["handoffId"]
        and result.get("responseAsserted") is False
        and task_work_is_idle(result)
        and not any(key.endswith("Error") for key in result)
    )


def finish_desktop_session():
    runtime = DesktopSession(TEMP)
    if not runtime.state_path.exists():
        return
    report = {}
    vm_log = Path.home() / VM_LOG
    app = None
    checkpoint = None
    failure = None
    cleanup_errors = []
    evidence_available = False
    try:
        app, checkpoint, _ = runtime.load()
    except Exception as exc:
        checkpoint = runtime.vm_checkpoint
        failure = exc
        report["error"] = str(exc)
    if app is not None:
        try:
            wait_for_vm_startup(vm_log, checkpoint, app, report, "startup-before-stop", timeout=0)
        except (OSError, RuntimeError) as exc:
            failure = failure or exc
            report.setdefault("error", str(exc))
        try:
            stop_app(app)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            cleanup_errors.append(str(exc))
    try:
        stop_desktop_processes()
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        cleanup_errors.append(str(exc))
    try:
        runtime.clear()
    except OSError as exc:
        cleanup_errors.append(str(exc))
    if cleanup_errors:
        report["cleanupError"] = "; ".join(cleanup_errors)
    if checkpoint is not None:
        summary = vm_event_summary(vm_log, checkpoint)
        report["vmStartupAfterCleanup"] = summary
        evidence_available = summary.get(
            "status"
        ) == "available" and "startup_complete" in summary.get("eventTypes", [])
        if not evidence_available:
            evidence_error = RuntimeError(
                "VM startup evidence is unavailable or incomplete during final cleanup"
            )
            failure = failure or evidence_error
            report["vmEvidenceError"] = str(evidence_error)
        elif error := vm_startup_cleanup_error(summary):
            known_health_failure = bool(
                {"guest_vsock_timeout", "startup_failed", "auto_reinstall"}
                & set(summary.get("eventTypes", []))
            )
            failure = failure or (
                DesktopHealthError(error) if known_health_failure else RuntimeError(error)
            )
            report.setdefault("error", error)
    softened = False
    if (
        evidence_available
        and not cleanup_errors
        and isinstance(failure, (DesktopExited, DesktopHealthError))
    ):
        try:
            softened = failed_quarantined_handoff(runtime)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            failure = exc
            report["provenanceError"] = str(exc)
    report["quarantinePreserved"] = softened
    save("desktop-session-cleanup.json", json.dumps(report, indent=2))
    if cleanup_errors:
        raise RuntimeError("Could not confirm Desktop shutdown and saved-state removal")
    if failure is not None and not softened:
        raise failure


if __name__ == "__main__":
    if sys.argv[1:] == ["--finish-session"]:
        finish_desktop_session()
        sys.exit(0)
    private = Path(sys.argv[1])
    capability = sys.argv[2] if len(sys.argv) > 2 else "inference"
    if capability in {"inference-file", "inference-mcp"}:
        result = run_inference_task(private, capability.removeprefix("inference-"))
    else:
        result = main(private, capability)
    sys.exit(result)
