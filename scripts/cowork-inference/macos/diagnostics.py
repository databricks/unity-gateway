import heapq
import json
import os
import platform
import re
from datetime import UTC, datetime
from pathlib import Path


class ProbeStopped(TimeoutError):
    pass


# Runtime directories hold one entry per proxy identity; the limits keep connector-trace
# discovery bounded on machines that accumulated many.
_TRACE_DIRECTORY_LIMIT = 1024
_TRACE_FILE_LIMIT = 32
_TRACE_EVENT_LIMIT = 512
_TRACE_TAIL_BYTES = 200_000


def process_group_members(snapshot, group):
    members = []
    count = 0
    unparsed_rows = 0
    for line in snapshot.splitlines():
        try:
            pid, ppid, pgid, uid, ruid, state, command = line.split(maxsplit=6)
            pid, ppid, pgid, uid, ruid = map(int, (pid, ppid, pgid, uid, ruid))
        except ValueError:
            unparsed_rows += 1
            continue
        if pgid != group:
            continue
        count += 1
        if len(members) == 32:
            continue
        executable = Path(command).name
        members.append(
            {
                "pid": pid,
                "ppid": ppid,
                "pgid": pgid,
                "uid": uid,
                "ruid": ruid,
                "state": state if re.fullmatch(r"[A-Za-z+<>-]{1,16}", state) else "unknown",
                # Arbitrary executable names can contain user data; retain only known helpers.
                "executable": executable
                if executable
                in {"screencapture", "Claude", "Python", "python3", "osascript", "swift"}
                else "other",
            }
        )
    return {"members": members, "member_count": count, "unparsed_rows": unparsed_rows}


def redact(text):
    for key in (
        "DATABRICKS_BEARER",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "DATABRICKS_CLIENT_SECRET",
        "UG_COWORK_PAT",
    ):
        secret = os.environ.get(key)
        if secret:
            text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"\bsk-ant-[A-Za-z0-9_-]+", "[REDACTED]", text)
    text = re.sub(r"\bdapi[0-9a-f]{32}(-\d+)?\b", "[REDACTED]", text)
    text = re.sub(r"(?i)\bBearer\s+[^\s\"'<>]+", "Bearer [REDACTED]", text)
    return re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", "[REDACTED]", text)


COUNT_FIELDS = ("windows", "nodes", "sheets", "textAreas", "appPid")


def ci_identifier(name, pattern):
    value = os.environ.get(name, "")
    return value if re.fullmatch(pattern, value) else None


def capture_folder_navigation(desktop, folder, stage):
    report = {
        "at": datetime.now(UTC).isoformat(),
        "stage": stage,
        "runId": ci_identifier("GITHUB_RUN_ID", r"[0-9]{1,20}"),
        "runAttempt": ci_identifier("GITHUB_RUN_ATTEMPT", r"[0-9]{1,10}"),
        "commit": ci_identifier("GITHUB_SHA", r"[0-9a-fA-F]{40}"),
        "sessionId": None,
        "requestId": None,
        "captureStatus": "unavailable",
    }
    try:
        state = json.loads(desktop.ui("folder-state", folder, timeout=3))
        booleans = ("appActive", "goToSheet", "pathFieldPresent", "pickerReady")
        counts = ("selectedRows", "sheetCount")
        if (
            isinstance(state, dict)
            and all(type(state.get(key)) is bool for key in booleans)
            and (state.get("pathFieldFocused") is None or type(state["pathFieldFocused"]) is bool)
        ):
            report.update({key: state[key] for key in booleans})
            report["pathFieldFocused"] = state.get("pathFieldFocused")
            report.update(
                {key: min(100, max(0, state[key])) for key in counts if type(state.get(key)) is int}
            )
            report["captureStatus"] = "available"
    except ProbeStopped:
        raise
    except Exception:
        pass  # Diagnostics cannot replace the original picker failure.
    try:
        desktop.save(f"folder-{stage}.json", json.dumps(report))
    except ProbeStopped:
        raise
    except Exception:
        pass


def _trace_mtime(path):
    try:
        return path.stat().st_mtime_ns
    except ProbeStopped:
        raise
    except OSError:
        return 0


class _TraceScan:
    """Scan state the transport-log generator updates as it discovers sources."""

    def __init__(self):
        self.root_status = None
        self.errors = 0
        self.truncated = False


def _transport_logs(root, scan):
    """Enumerate transport logs; scan.root_status distinguishes a missing root from an empty one."""
    # Discovery stays bounded and mtime-ranked: directories are ranked before their
    # contents are read, so the cap keeps the newest runtime directories — the ones
    # holding this run's sessions — regardless of iteration order.
    try:
        directories = [(mtime, entry) for entry in root.iterdir() if (mtime := _trace_mtime(entry))]
    except ProbeStopped:
        raise
    except FileNotFoundError:
        scan.root_status = "missing"
        return
    except OSError:
        scan.root_status = "unreadable"
        scan.errors += 1
        return
    scan.root_status = "present"
    if len(directories) > _TRACE_DIRECTORY_LIMIT:
        scan.truncated = True
        directories.sort(key=lambda entry: entry[0], reverse=True)
        del directories[_TRACE_DIRECTORY_LIMIT:]
    for _mtime, directory in directories:
        try:
            for path in directory.iterdir():
                if path.name in {"transport.log", "transport.log.1"}:
                    yield path
        except ProbeStopped:
            raise
        except (NotADirectoryError, FileNotFoundError):
            continue
        except OSError:
            scan.errors += 1


def capture_connector_trace(root, evidence, started_ms):
    """Retain bounded proxy lifecycle metadata when connector readiness fails."""
    ended_ms = int(datetime.now(UTC).timestamp() * 1000)
    scan = _TraceScan()
    paths = heapq.nlargest(_TRACE_FILE_LIMIT + 1, _transport_logs(root, scan), key=_trace_mtime)
    events = []
    sources = {}
    unreadable = 0
    sequence = 0
    truncated = len(paths) > _TRACE_FILE_LIMIT
    for path in paths[:_TRACE_FILE_LIMIT]:
        source = sources.setdefault(path.parent, len(sources))
        try:
            with path.open("rb") as stream:
                size = path.stat().st_size
                truncated |= size > _TRACE_TAIL_BYTES
                stream.seek(max(0, size - _TRACE_TAIL_BYTES))
                lines = (
                    stream.read(_TRACE_TAIL_BYTES).decode("utf-8", errors="replace").splitlines()
                )
        except ProbeStopped:
            raise
        except OSError:
            unreadable += 1
            continue
        for line in lines:
            if not line.startswith("mcp-diagnostic "):
                continue
            try:
                event = json.loads(line.removeprefix("mcp-diagnostic "))
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict) or type(event.get("timestamp_ms")) is not int:
                continue
            if (
                not started_ms <= event["timestamp_ms"] <= ended_ms
                or not isinstance(event.get("event"), str)
                or event["event"]
                not in {
                    "session_start",
                    "session_end",
                    "session_error",
                    "request_start",
                    "transport",
                    "diagnostic_dropped",
                }
            ):
                continue
            safe = {
                "source": source,
                "timestamp_ms": event["timestamp_ms"],
                "event": event["event"],
            }
            for key in ("session_id", "request_id"):
                value = event.get(key)
                if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{16}|backend", value):
                    safe[key] = value
            for key in ("elapsed_ms", "status", "dropped_count"):
                value = event.get(key)
                if type(value) is int and 0 <= value <= 86_400_000:
                    safe[key] = value
            if event.get("method") in ("GET", "POST", "DELETE", "OTHER"):
                safe["method"] = event["method"]
            phase = event.get("phase")
            if isinstance(phase, str) and re.fullmatch(
                r"(?:connection|http11|http2)\."
                r"(?:connect_tcp|start_tls|send_request_headers|send_request_body|"
                r"receive_response_headers|receive_response_body|response_closed)\."
                r"(?:started|complete|failed)",
                phase,
            ):
                safe["phase"] = phase
            error_type = event.get("error_type")
            if isinstance(error_type, str):
                safe["error_type"] = (
                    error_type
                    if error_type
                    in {
                        "ProxyAuthError",
                        "ConnectError",
                        "ConnectTimeout",
                        "ReadTimeout",
                        "RemoteProtocolError",
                        "ConnectionError",
                        "TimeoutError",
                        "RuntimeError",
                        "ValueError",
                        "CancelledError",
                    }
                    else "other"
                )
            item = (safe["timestamp_ms"], sequence, safe)
            sequence += 1
            if len(events) < _TRACE_EVENT_LIMIT:
                heapq.heappush(events, item)
            else:
                truncated = True
                heapq.heappushpop(events, item)
    result = {
        "event": "connector_readiness_failure",
        "connector": "web_search",
        # Proxy traces have session IDs but do not identify the Desktop connector.
        "traceConnector": None,
        "at": datetime.now(UTC).isoformat(),
        "runId": ci_identifier("GITHUB_RUN_ID", r"\d{1,32}"),
        "runAttempt": ci_identifier("GITHUB_RUN_ATTEMPT", r"\d{1,8}"),
        "job": ci_identifier("GITHUB_JOB", r"[A-Za-z0-9_-]{1,100}"),
        "commit": ci_identifier("GITHUB_SHA", r"[0-9a-f]{40}"),
        "jobUrl": None,
        "pythonVersion": platform.python_version(),
        "windowStartMs": started_ms,
        "traceRoot": scan.root_status,
        "filesObserved": min(len(paths), _TRACE_FILE_LIMIT),
        "filesUnreadable": unreadable,
        "scanErrors": scan.errors,
        "truncated": truncated or scan.truncated,
        "events": [event for _, _, event in sorted(events)],
    }
    (evidence / "connector-trace.json").write_text(json.dumps(result), encoding="utf-8")


def capture_connector_trace_safely(root, evidence, started_ms, report):
    try:
        capture_connector_trace(root, evidence, started_ms)
    except ProbeStopped:
        raise
    except (OSError, ValueError, TypeError, RecursionError):
        report["connectorTraceCapture"] = "unavailable"


def record_prompt_failure(output, evidence, base_evidence, capability):
    event = {
        "event": "prompt_control_unavailable",
        "at": datetime.now(UTC).isoformat(),
        "operation": "type",
        "capability": capability
        if capability in {"inference", "file", "skill", "mcp", "routing-on", "routing-off"}
        else None,
        "runId": ci_identifier("GITHUB_RUN_ID", r"\d{1,32}"),
        "runAttempt": ci_identifier("GITHUB_RUN_ATTEMPT", r"\d{1,8}"),
        "job": ci_identifier("GITHUB_JOB", r"[A-Za-z0-9_-]{1,100}"),
        "commit": ci_identifier("GITHUB_SHA", r"[0-9a-f]{40}"),
        "jobUrl": None,
        "sessionId": None,
        "traceId": None,
        "pythonVersion": platform.python_version(),
        "captureStatus": "unavailable",
    }
    try:
        with (base_evidence / "version.txt").open(encoding="utf-8") as version_file:
            version = version_file.read(128).strip()
        event["desktopVersion"] = version if re.fullmatch(r"\d+(?:\.\d+){1,3}", version) else None
    except ProbeStopped:
        raise
    except (OSError, UnicodeError):
        event["desktopVersion"] = None
    try:
        if len(output) > 8192:
            raise ValueError("diagnostic too large")
        data = json.loads(output)
        if not isinstance(data, dict):
            raise ValueError("diagnostic is not an object")
        counts = {name: data.get(name) for name in COUNT_FIELDS}
        if any(type(value) is not int or not 0 <= value <= 1_000_000 for value in counts.values()):
            raise ValueError("invalid count")
        if type(data.get("activeNewTaskTitleSeen")) is not bool:
            raise ValueError("invalid title flag")
        statuses = {name: data.get(name) for name in ("childStatuses", "descriptionStatuses")}
        for values in statuses.values():
            if not isinstance(values, dict) or len(values) > 32:
                raise ValueError("invalid status counts")
            if any(
                not isinstance(key, str)
                or not re.fullmatch(r"-?\d{1,6}", key)
                or type(value) is not int
                or not 0 <= value <= 1_000_000
                for key, value in values.items()
            ):
                raise ValueError("invalid status count")
        event.update(counts, activeNewTaskTitleSeen=data["activeNewTaskTitleSeen"], **statuses)
        event["captureStatus"] = "available"
    except (TypeError, ValueError, RecursionError):
        pass
    try:
        path = evidence / "prompt-ax-failures.jsonl"
        if not path.exists() or path.stat().st_size < 16_384:
            with path.open("a", encoding="utf-8") as result:
                result.write(json.dumps(event) + "\n")
    except ProbeStopped:
        raise
    except OSError:
        pass
