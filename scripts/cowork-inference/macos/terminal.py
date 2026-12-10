import argparse
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from diagnostics import process_group_members, redact
from guest_boot import GuestBootObserver

from ucode.os_compatibility import subprocess_cross_os as process

VM_STARTUP_TIMEOUT_SECONDS = 1500
VM_WARMUP_TIMEOUT_SECONDS = 240
PROBE_TIMEOUT_SECONDS = 900 + VM_STARTUP_TIMEOUT_SECONDS + VM_WARMUP_TIMEOUT_SECONDS
PROBE_CLEANUP_SECONDS = 90
REQUIRED_PROBE_ENVIRONMENT = (
    "UCODE_TEST_WORKSPACE",
    "DATABRICKS_BEARER",
    "RUNNER_TEMP",
    "GITHUB_ACTIONS",
    "PATH",
)
OPTIONAL_PROBE_ENVIRONMENT = (
    "UG_COWORK_PROVIDER",
    "UG_COWORK_MODEL",
    "UG_COWORK_VERIFY_MODEL",
    "UG_COWORK_RELAY",
    "UG_COWORK_MCP",
    "UG_COWORK_ROUTING_BOOTSTRAP",
    "UG_COWORK_REUSE_DESKTOP",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "GITHUB_RUN_ID",
    "GITHUB_RUN_ATTEMPT",
    "GITHUB_JOB",
    "GITHUB_SHA",
    "GITHUB_SERVER_URL",
    "GITHUB_REPOSITORY",
    "UG_MOCK_LLM_URL",
    "UG_MOCK_LLM_MODE",
    "UG_MOCK_LLM_STATE_DIR",
    "UG_MOCK_CA_CERT",
    "UG_MOCK_CA_BUNDLE",
)
TERMINAL_TIMEOUT_SECONDS = PROBE_TIMEOUT_SECONDS + PROBE_CLEANUP_SECONDS + 30


def stop_process_group(private):
    pid_file = private / "pid.txt"
    if not pid_file.exists():
        return
    group = int(pid_file.read_text())
    if group <= 1 or group == os.getpgrp():
        raise RuntimeError("Refusing to terminate the runner process group")
    status = private / "status.txt"
    if not status.exists():
        try:
            os.kill(group, signal.SIGTERM)
            deadline = time.monotonic() + PROBE_CLEANUP_SECONDS
            while time.monotonic() < deadline and not status.exists():
                os.kill(group, 0)
                time.sleep(0.1)
        except ProcessLookupError:
            pass
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(group, sig)
        except ProcessLookupError:
            return
        except PermissionError as exc:
            try:
                snapshot = process.run(
                    ["/bin/ps", "-axo", "pgid=,stat="],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=10,
                )
                if not snapshot.stdout.strip():
                    raise ValueError("ps returned no processes")
                live = any(
                    int(pgid) == group and not state.startswith("Z")
                    for pgid, state in (line.split() for line in snapshot.stdout.splitlines())
                )
            except (OSError, ValueError, subprocess.SubprocessError) as inspection:
                raise RuntimeError(
                    f"Cannot inspect probe process group {group} after {sig.name} denied: {inspection}"
                ) from exc
            if live:
                raise RuntimeError(
                    f"{sig.name} denied for live probe process group {group}: {exc}"
                ) from exc
            # Zombies cannot execute or spawn; no live members remain in this group.
            return
        if sig == signal.SIGTERM:
            time.sleep(2)


def cleanup(private, failure, capability="inference"):
    errors = []
    try:
        stop_process_group(private)
    except (OSError, ValueError, RuntimeError) as exc:
        errors.append(f"Stop probe process group: {exc}")
    evidence = Path(os.environ["RUNNER_TEMP"]) / "macos-cowork-evidence"
    if capability != "inference":
        evidence /= capability
    try:
        evidence.mkdir(parents=True, exist_ok=True)
        if errors:
            snapshot = {
                "time_unix": time.time(),
                "runner_uid": os.getuid() if os.name == "posix" else None,
            }
            try:
                group = int((private / "pid.txt").read_text())
                snapshot["probe_pgid"] = group
                processes = process.run(
                    ["/bin/ps", "-axo", "pid=,ppid=,pgid=,uid=,ruid=,stat=,comm="],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=3,
                )
                snapshot.update(process_group_members(processes.stdout, group))
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                snapshot["inspection_error"] = type(exc).__name__
            try:
                (evidence / "cleanup-processes.json").write_text(json.dumps(snapshot, indent=2))
            except OSError as exc:
                print(
                    f"Cleanup process snapshot unavailable: {type(exc).__name__}", file=sys.stderr
                )
        for source, destination in (("output.txt", "terminal.txt"), ("native.log", "native.log")):
            try:
                path = private / source
                if path.exists():
                    offset_path = private / "native-offset.txt"
                    offset = (
                        int(offset_path.read_text())
                        if source == "native.log"
                        and capability != "inference"
                        and offset_path.exists()
                        else 0
                    )
                    data = path.read_bytes()
                    if offset < 0 or offset > len(data):
                        raise ValueError("Invalid native log phase offset")
                    text = data[offset:].decode("utf-8", errors="replace")
                    (evidence / destination).write_text(redact(text))
            except (OSError, ValueError) as exc:
                errors.append(str(exc))
        if failure or errors:
            with (evidence / "terminal.txt").open("a") as log:
                log.write(redact("\n".join(filter(None, [failure, *errors]))))
    except OSError as exc:
        errors.append(str(exc))
    finally:
        try:
            shutil.rmtree(private)
        except OSError as exc:
            errors.append(str(exc))
    for error in errors:
        print(redact(f"Probe cleanup failed: {error}"), file=sys.stderr)
    return errors


def main():
    if sys.platform != "darwin":
        raise SystemExit("Use a disposable macOS GitHub Actions runner")
    parser = argparse.ArgumentParser()
    parser.add_argument("--child", type=Path)
    parser.add_argument(
        "--capability",
        choices=(
            "inference",
            "inference-file",
            "inference-mcp",
            "file",
            "skill",
            "mcp",
            "routing-on",
            "routing-off",
        ),
        default="inference",
    )
    args = parser.parse_args()
    if args.child:
        environment = args.child
        os.environ.update(json.loads(environment.read_text()))
        environment.unlink()
        if state_dir := os.environ.get("UG_MOCK_LLM_STATE_DIR", "").strip():
            proxy_env_file = Path(state_dir) / "proxy-env.json"
            if proxy_env_file.is_file():
                for k, v in json.loads(proxy_env_file.read_text(encoding="utf-8")).items():
                    if isinstance(v, str) and v:
                        os.environ[k] = v
        if os.getpgrp() != os.getpid():
            os.setsid()
        (environment.parent / "pid.txt").write_text(str(os.getpid()))
        os.execv(
            sys.executable,
            [
                sys.executable,
                str(Path(__file__).with_name("probe.py")),
                str(environment.parent),
                args.capability,
            ],
        )
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Use a disposable macOS GitHub Actions runner")
    observer = GuestBootObserver(
        Path.home() / "Library/Logs/Claude-3p/coworkd.log",
        Path(os.environ["RUNNER_TEMP"])
        / "macos-cowork-evidence"
        / f"guest-boot-{args.capability}.json",
        args.capability,
    )
    return run_observed(args.capability, observer, run_terminal)


def run_observed(capability, observer, run):
    observer.start()
    try:
        return run(capability)
    finally:
        observer.stop()


def run_terminal(capability="inference"):
    private = Path(tempfile.mkdtemp(prefix="macos-probe-", dir=os.environ["RUNNER_TEMP"]))
    environment = private / "environment.json"
    output = private / "output.txt"
    status = private / "status.txt"
    command = private / "probe.command"
    failure = ""
    capability_started = False
    try:
        environment.write_text(
            json.dumps(
                {key: os.environ[key] for key in REQUIRED_PROBE_ENVIRONMENT}
                | {key: os.environ[key] for key in OPTIONAL_PROBE_ENVIRONMENT if key in os.environ}
            )
        )
        environment.chmod(0o600)
        invocation = shlex.join(
            [
                sys.executable,
                str(Path(__file__).absolute()),
                "--child",
                str(environment),
                "--capability",
                capability,
            ]
        )
        command.write_text(
            "#!/bin/bash\n"
            "umask 077\n"
            f"{invocation} > {shlex.quote(str(output))} 2>&1\n"
            f"echo $? > {shlex.quote(str(status))}\n"
        )
        command.chmod(0o700)
        process.run(
            ["/usr/bin/open", "-a", "Terminal", str(command)],
            check=True,
            stdin=subprocess.DEVNULL,
            timeout=15,
        )
        deadline = time.monotonic() + TERMINAL_TIMEOUT_SECONDS
        reported = set()
        seen_lines = 0
        stages = {
            "UG gateway profile configured",
            "Gateway onboarding accepted",
            "Cowork VM warm-up requested",
            "Cowork task screen ready",
            "Cowork model selected",
            "Start task requested",
            "Cowork inference passed",
            "Cowork file passed",
            "Cowork mcp passed",
            "Cowork probe failed; see evidence",
        }
        while time.monotonic() < deadline:
            if output.exists():
                lines = output.read_text(errors="replace").splitlines(keepends=True)
                lines = [line.rstrip("\r\n") for line in lines if line.endswith("\n")]
                for line in lines[seen_lines:]:
                    starts_capability = (
                        capability in {"inference-file", "inference-mcp"}
                        and line == "Cowork inference passed"
                        and not capability_started
                    )
                    if starts_capability:
                        capability_started = True
                        deadline = time.monotonic() + TERMINAL_TIMEOUT_SECONDS
                    if (
                        line in stages or line.startswith(("Cowork wait: ", "Cowork probe error: "))
                    ) and line not in reported:
                        print(line, flush=True)
                        reported.add(line)
                    if starts_capability:
                        reported.clear()
                seen_lines = len(lines)
            if status.exists():
                result = status.read_text().strip()
                if result:
                    result = int(result)
                    break
            time.sleep(2)
        else:
            raise RuntimeError("Terminal probe did not finish within its phase time limits")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        failure = str(exc)
        raise
    finally:
        phase_capability = capability
        if capability in {"inference-file", "inference-mcp"}:
            phase_capability = (
                capability.removeprefix("inference-") if capability_started else "inference"
            )
        errors = cleanup(private, failure, phase_capability)
    if errors:
        raise RuntimeError("Terminal probe cleanup failed; see diagnostics")
    return result


if __name__ == "__main__":
    sys.exit(main())
