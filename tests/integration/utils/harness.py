"""Drive installed programs; never import the application under test."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import constants, model_names
from .constants import CLAUDE_TEST_MODEL, CODEX_TEST_MODEL

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def split_command(line: str) -> list[str]:
    """Split a command line the way the OS will when an agent runs it."""
    if os.name != "nt":
        return shlex.split(line)
    # ug writes Windows commands with list2cmdline; CreateProcess splits them like this.
    split = ctypes.windll.shell32.CommandLineToArgvW
    split.restype = ctypes.POINTER(ctypes.c_wchar_p)
    count = ctypes.c_int()
    argv = split(line, ctypes.byref(count))
    try:
        return [argv[index] for index in range(count.value)]
    finally:
        ctypes.windll.kernel32.LocalFree(argv)


def process_group_options() -> dict:
    if os.name == "posix":
        return {"start_new_session": True}
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {}


def codex_desktop_diagnostic_environment(artifacts: Path) -> dict[str, str]:
    return {
        **{
            key: os.environ[key]
            for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB", "GITHUB_SHA")
            if key in os.environ
        },
        "UG_CODEX_DESKTOP_DIAGNOSTICS_PATH": str(artifacts / "codex-desktop-routing-handoff.jsonl"),
    }


def clean_environment(home: Path) -> dict[str, str]:
    # An allowlist prevents a developer's agent keys, settings, plugins, Python
    # imports, and routing flags from silently changing the tested combination.
    keep = (
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "COMSPEC",
        "LANG",
        "LC_ALL",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        # Public package downloads can be shared without inheriting npm auth or settings.
        "NPM_CONFIG_CACHE",
        # ug's background service is installed with the session's systemd user manager or, on
        # Windows, as the session user's logon task.
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
        "USERNAME",
        "USERDOMAIN",
    )
    env = {key: os.environ[key] for key in keep if key in os.environ}
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_DATA_HOME": str(home / ".local/share"),
            "CLAUDE_CONFIG_DIR": str(home / ".claude"),
            "CODEX_HOME": str(home / ".codex"),
            "DATABRICKS_CONFIG_FILE": str(home / ".databrickscfg"),
            "DISABLE_AUTOUPDATER": "1",
            "CODEX_SPARKLE_ENABLED": "false",
            # agy requires the literal "true"; "1" leaves background updates enabled.
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
            "UCODE_RELAYED_PROXY_DIAGNOSTICS": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "NO_COLOR": "1",
            "TERM": "dumb",
            "COLUMNS": "160",
            "PYTHONNOUSERSITE": "1",
        }
    )
    if npm_cache := os.environ.get("UG_INTEGRATION_NPM_CACHE", ""):
        env["NPM_CONFIG_CACHE"] = npm_cache
    return env


def stop_process(proc: subprocess.Popen) -> None:
    """Reap the entire process group, including servers left by a failed agent."""
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        # The leader may have exited while a grandchild kept running.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    elif os.name == "nt" and proc.poll() is None:
        try:
            subprocess.run(
                [shutil.which("taskkill") or "taskkill", "/PID", str(proc.pid), "/T", "/F"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except subprocess.TimeoutExpired:
            proc.kill()
        if proc.poll() is None:
            proc.kill()
    proc.wait(timeout=5)


class _JobAccounting(ctypes.Structure):
    # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", ctypes.c_uint32),
        ("TotalProcesses", ctypes.c_uint32),
        ("ActiveProcesses", ctypes.c_uint32),
        ("TotalTerminatedProcesses", ctypes.c_uint32),
    ]


class WindowsJob:
    """A Windows job object holding a program and every process it starts.

    taskkill /T and Popen.wait reach only processes whose parent is still alive. A child that
    outlives its parent can keep a file under the session home open, and reading that file then
    fails with PermissionError."""

    def __init__(self):
        handle = ctypes.c_void_p
        self._kernel32 = kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._ntdll = ntdll = ctypes.WinDLL("ntdll")
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        kernel32.CreateJobObjectW.restype = handle
        kernel32.AssignProcessToJobObject.argtypes = [handle, handle]
        kernel32.QueryInformationJobObject.argtypes = [
            handle,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        kernel32.TerminateJobObject.argtypes = [handle, ctypes.c_uint]
        kernel32.CloseHandle.argtypes = [handle]
        ntdll.NtResumeProcess.argtypes = [handle]
        ntdll.NtResumeProcess.restype = ctypes.c_long
        self.handle = kernel32.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def popen(self, args, **options) -> subprocess.Popen:
        """Start ``args`` in the job.

        It starts suspended and runs only once it is in the job, so no child it starts escapes."""
        options["creationflags"] = options.get("creationflags", 0) | 0x4  # CREATE_SUSPENDED
        proc = subprocess.Popen(args, **options)
        try:
            process = ctypes.c_void_p(int(proc._handle))  # type: ignore[attr-defined]
            if not self._kernel32.AssignProcessToJobObject(self.handle, process):
                raise ctypes.WinError(ctypes.get_last_error())
            if status := self._ntdll.NtResumeProcess(process):
                raise OSError(f"NtResumeProcess failed with NTSTATUS {status & 0xFFFFFFFF:#010x}")
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        return proc

    def active_processes(self) -> int:
        info = _JobAccounting()
        if not self._kernel32.QueryInformationJobObject(
            self.handle, 1, ctypes.byref(info), ctypes.sizeof(info), None
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return info.ActiveProcesses

    def wait_until_empty(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while self.active_processes():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
        return True

    def close(self) -> None:
        """End every process still in the job, wait for them to exit, and release the job."""
        if not self.handle:
            return
        self._kernel32.TerminateJobObject(self.handle, 1)
        self.wait_until_empty(10)
        self._kernel32.CloseHandle(self.handle)
        self.handle = None


def _login_values(raw: str | None) -> list[str]:
    """The GitHub Copilot app login's token and account names, which evidence must not show."""
    try:
        login = json.loads(raw or "")
    except ValueError:
        return []
    if not isinstance(login, dict):
        return []
    return [str(login[key]) for key in ("token", "login", "account_id") if login.get(key)]


def redact_text(text: str, env: dict[str, str], *, strip_ansi: bool = True) -> str:
    names = (
        "DATABRICKS_BEARER",
        "DATABRICKS_SECOND_BEARER",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "UG_INTEGRATION_CLAUDE_OAUTH_TOKEN",
        "CODEX_ACCESS_TOKEN",
        "UG_INTEGRATION_CODEX_ACCESS_TOKEN",
        "DATABRICKS_CLIENT_SECRET",
        "UG_CUJ_SP_CLIENT_SECRET",
        "UG_BUDGET_CUJ_SP_CLIENT_SECRET",
        "MDM_E2E_PROVISION_CLIENT_SECRET",
        "MDM_E2E_CALLER_CLIENT_SECRET",
        "UG_BENCH_CLIENT_SECRET",
        "SLACK_WEBHOOK",
        "UG_COWORK_PAT",
        "UG_INTEGRATION_ISSUER_BEARER",
        "CODEX_OAUTH_TOKEN",
        "E2E_ADMIN_SP_CLIENT_SECRET",
        "UG_ANTHROPIC_MPS_CLIENT_SECRET",
        "UG_CLI_REVIEW_BOT_SP_CLIENT_SECRET",
        "SLACK_WEBHOOK_UG_CODING_AGENTS_POD",
        "GH_TOKEN",
        "COPILOT_SEAT_GITHUB_TOKEN",
        "UG_INTEGRATION_COPILOT_SEAT_GITHUB_TOKEN",
        "COPILOT_APP_LOGIN",
        "UG_INTEGRATION_COPILOT_APP_LOGIN",
    )
    values = [value for name in names for value in (os.environ.get(name), env.get(name))]
    for name in ("COPILOT_APP_LOGIN", "UG_INTEGRATION_COPILOT_APP_LOGIN"):
        values.extend(_login_values(os.environ.get(name)))
    secrets = {
        variant
        for value in values
        if value and value.strip()
        for token in (value, value.strip())
        for variant in (token, json.dumps(token)[1:-1])
    }
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "<redacted>")
    return ANSI.sub("", text) if strip_ansi else text


def _without_models(message: object, line: str) -> str:
    """An app-server ``line`` with a count in place of the models it lists."""
    result = message.get("result") if isinstance(message, dict) else None
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, list) or not any(isinstance(m, dict) and "model" in m for m in data):
        return line
    return json.dumps({**message, "result": {**result, "data": f"{len(data)} models"}}) + "\n"


class UserSession:
    def __init__(self, root: Path, project_root: Path, binary: Path, artifacts: Path):
        self.home = root / "home"
        self.cwd = project_root / "project with spaces"
        self.home.mkdir(parents=True)
        self.cwd.mkdir()
        self.binary = binary
        self.env = clean_environment(self.home)
        router_name = os.environ.get("UG_INTEGRATION_SMART_ROUTER_NAME", "").strip()
        if router_name:
            self.env["SMART_ROUTER_NAME"] = router_name
        self.artifacts = artifacts
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.commands = 0
        self._storage_reported = False
        self._unannounced_models: frozenset[str] = frozenset()
        self._scanned_state: tuple[int, int] | None = None

    def unannounced_models(self) -> frozenset[str]:
        """Patterns for the models in ug's state, kept after `ug revert` deletes it."""
        try:
            path = self.home / ".ucode/state.json"
            stat = path.stat()
            version = (stat.st_mtime_ns, stat.st_size)
            if version != self._scanned_state:
                # Rebound, not updated in place: reader threads redact at the same time.
                self._unannounced_models |= model_names.unannounced_patterns(path.read_text())
                self._scanned_state = version
        except (OSError, ValueError):
            pass
        return self._unannounced_models

    def redact(self, text: str, *, strip_ansi: bool = True) -> str:
        text = redact_text(text, self.env, strip_ansi=strip_ansi)
        return model_names.mask(text, self.unannounced_models())

    def run(
        self,
        *args: str,
        timeout: int = 120,
        ok: bool = True,
        binary: Path | None = None,
        input_text: str | None = None,
        strip_ansi: bool = True,
    ):
        command = [str(binary or self.binary), *args]
        proc = subprocess.Popen(
            command,
            cwd=self.cwd,
            env=self.env,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            **process_group_options(),
        )
        timed_out = False
        try:
            stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            stop_process(proc)
            stdout, stderr = proc.communicate(timeout=5)
        finally:
            stop_process(proc)
        result = subprocess.CompletedProcess(
            command,
            proc.returncode,
            self.redact(stdout, strip_ansi=strip_ansi),
            self.redact(stderr, strip_ansi=strip_ansi),
        )
        self.commands += 1
        self.record(
            f"command-{self.commands}.json",
            {
                "argv": command,
                "returncode": result.returncode,
                "timed_out": timed_out,
                "stdin": input_text,
                "stdout": result.stdout,
                "stderr": result.stderr,
            },
        )
        detail = f"{command}\n{result.stdout}\n{result.stderr}"
        assert not timed_out, f"Command exceeded {timeout}s:\n{detail}"
        if ok:
            assert result.returncode == 0, detail
        return result

    def which(self, name: str) -> Path:
        # Windows CreateProcess ignores PATHEXT, so npm's `claude.cmd`-style shims need a full path.
        resolved = shutil.which(name, path=self.env.get("PATH"))
        assert resolved, f"{name} is not on the session PATH"
        return Path(resolved)

    def choose_codex_windows_sandbox(self) -> None:
        # The Codex TUI asks users to pick a Windows sandbox on first run; `codex exec` can't ask
        # and rejects every shell command until one is configured.
        if os.name != "nt":
            return
        config = self.home / ".codex/config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        existing = config.read_text(encoding="utf-8") if config.is_file() else ""
        if "[windows]" not in existing:
            config.write_text(existing + '\n[windows]\nsandbox = "unelevated"\n', encoding="utf-8")

    def record(self, name: str, value: object) -> None:
        path = self.artifacts / name
        text = model_names.hide(self.redact(json.dumps(value, indent=2)))
        try:
            path.write_text(text)
        except OSError as error:
            # The report is best-effort; losing the original I/O error would hide the real failure.
            try:
                self._report_storage_error(path, error, text)
            except Exception as report_error:
                try:
                    print(
                        "Integration storage report failed: " + self.redact(repr(report_error)),
                        flush=True,
                    )
                except Exception:
                    pass
            raise error

    def _report_storage_error(self, path: Path, error: OSError, text: str) -> None:
        # The runner's temp volume can disappear, so diagnostics must not need another file write.
        print("Unwritten integration evidence:\n" + text[-16000:], flush=True)
        if self._storage_reported:
            # Volume state and the Windows inspection are identical for every failed write.
            return
        self._storage_reported = True

        def describe(error):
            return {
                "error": str(error),
                "errno": error.errno,
                "winerror": getattr(error, "winerror", None),
            }

        state = {"time": time.time(), "write": describe(error), "paths": []}
        for target in (path, path.parent, self.home, self.cwd, Path(path.anchor)):
            entry = {"path": str(target), "length": len(str(target))}
            try:
                info = target.stat()
                entry.update(device=info.st_dev, mode=info.st_mode)
            except OSError as inspection_error:
                entry.update(describe(inspection_error))
            state["paths"].append(entry)
        try:
            state["volume"] = shutil.disk_usage(path.anchor)._asdict()
        except OSError as inspection_error:
            state["volume"] = describe(inspection_error)
        print("Integration storage failure: " + self.redact(json.dumps(state)), flush=True)
        if os.name != "nt":
            return
        system = Path(self.env.get("SYSTEMROOT", "C:/Windows"))
        try:
            result = subprocess.run(
                [
                    str(system / "System32/WindowsPowerShell/v1.0/powershell.exe"),
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "Get-Volume | Select-Object DriveLetter,HealthStatus,OperationalStatus,Size,SizeRemaining | Format-List; "
                    "Get-Disk | Select-Object Number,HealthStatus,OperationalStatus,Size | Format-List; "
                    "Get-WinEvent -FilterHashtable @{LogName='System';StartTime=(Get-Date).AddMinutes(-15)} -MaxEvents 200 "
                    "| Where-Object ProviderName -Match 'disk|stor|Ntfs|volmgr|partmgr' "
                    "| Select-Object -First 20 TimeCreated,Id,ProviderName,LevelDisplayName,Message | Format-List",
                ],
                cwd=system,
                # The session env lacks Windows module paths and points profiles at the
                # failing temp volume, so the inspection uses the runner's own environment.
                env=os.environ.copy(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            print(
                "Windows storage inspection: "
                + str(result.returncode)
                + "\n"
                + self.redact(result.stdout + result.stderr)[-16000:],
                flush=True,
            )
        except (OSError, subprocess.SubprocessError) as inspection_error:
            print(
                "Windows storage inspection failed: " + self.redact(str(inspection_error)),
                flush=True,
            )

    def record_claude_gateway_diagnostics(self, expected_ids: list[str]) -> None:
        path = Path(self.env["CLAUDE_CONFIG_DIR"]) / "cache/gateway-models.json"
        try:
            contents = self.redact(path.read_text(encoding="utf-8", errors="replace"))
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            contents = None
            mtime_ns = None
        debug_path = self.home / "claude-discovery-debug.log"
        try:
            # Redact before truncation so a credential crossing the tail boundary stays hidden.
            debug_tail = self.redact(debug_path.read_text(encoding="utf-8", errors="replace"))[
                -16000:
            ]
            debug_read_error = None
        except OSError as error:
            debug_tail = None
            debug_read_error = type(error).__name__
        self.record(
            "claude-gateway-cache-diagnostics.json",
            {
                "path": str(path),
                "expected_ids": expected_ids,
                "contents": contents,
                "mtime_ns": mtime_ns,
                "startup_debug_path": str(debug_path),
                "startup_debug_tail": debug_tail,
                "startup_debug_read_error": debug_read_error,
            },
        )

    def state(self) -> dict:
        return json.loads((self.home / ".ucode/state.json").read_text())

    def workspace_state(self) -> dict:
        state = self.state()
        return state["workspaces"][state["current_workspace"]]

    def routing_log(self, agent: str) -> str:
        name = "claude-v2-pty.log" if agent == "claude" else "codex-v2-interposer.log"
        path = self.home / ".ucode" / name
        assert path.is_file(), f"No routing log was written: {name}"
        value = path.read_text()
        self.record(name + ".json", {"log": value})
        return value

    def model_for_explicit_case(self, agent: str) -> str:
        """Use a real discovered model only when testing an explicit model option."""
        model = os.environ.get(f"UG_INTEGRATION_{agent.upper()}_MODEL", "").strip()
        source = "runner override"
        if not model:
            state = self.state()
            workspace = state["workspaces"][state["current_workspace"]]
            if agent == "opencode":
                # OpenCode keeps one model list per provider; its GPT models are the openai one.
                models = (workspace.get("opencode_models") or {}).get("openai")
                assert models, (
                    "ug configure stored no GPT models for OpenCode (opencode_models has no "
                    "non-empty 'openai' bucket); use --opencode-model to reproduce a specific model."
                )
            else:
                models = workspace[f"{agent}_models"]
            values = models.values() if isinstance(models, dict) else models
            prefix = "system.ai.claude-" if agent == "claude" else "system.ai.gpt-"
            usable = [
                value for value in values if value.startswith(prefix) and "astra" not in value
            ]
            # Prefer the pinned test model: discovery can list a new model before the gateway serves
            # it (e.g. a fresh Claude release returning 404), which would fail unrelated PRs.
            preferred = CLAUDE_TEST_MODEL if agent == "claude" else CODEX_TEST_MODEL
            model = preferred if preferred in usable else next(iter(usable), "")
            source = "ug configure discovery"
        assert model, (
            f"ug configure found no system.ai model for {agent}; use --{agent}-model to reproduce a specific model."
        )
        self.record("model.json", {"model": model, "source": source})
        return model

    def assert_not_routed(self) -> None:
        # These are user-visible diagnostics produced only by routing wrappers.
        for name in ("codex-v2-interposer.log", "claude-v2-pty.log"):
            assert not (self.home / ".ucode" / name).exists(), f"Unexpected routing: {name}"

    def claude_gateway_models(self, name: str = "claude-gateway-models") -> list[dict]:
        """Inspect Claude Code's own cache after its model picker launched and exited."""
        path = Path(self.env["CLAUDE_CONFIG_DIR"]) / "cache/gateway-models.json"
        assert path.is_file(), f"Claude Code did not create its gateway model cache: {path}"
        payload = json.loads(path.read_text())
        models = payload.get("models") if isinstance(payload, dict) else None
        assert isinstance(models, list), f"Claude's gateway model cache has no list: {type(models)}"
        invalid = [model for model in models if not isinstance(model, dict)]
        assert not invalid, f"Invalid Claude gateway model entries: {invalid!r}"
        self.record_models(name, [model.get("id") for model in models])
        return models

    def record_models(self, name: str, ids: list) -> None:
        """Save how many models a listing had and which test models were in it, not the listing:
        it can name models that aren't announced."""
        used = {value for key, value in vars(constants).items() if key.endswith("_MODEL")}
        found = sorted(used.intersection(model for model in ids if isinstance(model, str)))
        self.record(f"{name}.json", {"count": len(ids), "test_models": found})

    def claude_gateway_model_ids(self, name: str = "claude-gateway-models") -> list[str]:
        """Read IDs from Claude Code's own post-launch gateway catalog cache."""
        models = self.claude_gateway_models(name)
        ids = [model.get("id") for model in models if isinstance(model, dict)]
        invalid = [model for model in models if not isinstance(model.get("id"), str)]
        assert not invalid, f"Claude gateway model entries without an id: {invalid!r}"
        return ids

    def claude_gateway_cache_ready(self, expected_ids: list[str] | None = None) -> bool:
        """Report whether Claude's gateway cache has landed, without asserting.

        Claude Code writes ``cache/gateway-models.json`` asynchronously while the
        model picker discovers the gateway catalog, so a test must wait for the
        cache before reading it or capturing the picker.  Return True once the
        cache is a well-formed, non-empty catalog and, when ``expected_ids`` is
        given, contains every one of them.  Tolerate a missing or half-written
        file by returning False so callers can poll.
        """
        path = Path(self.env["CLAUDE_CONFIG_DIR"]) / "cache/gateway-models.json"
        try:
            payload = json.loads(path.read_text())
        except (OSError, ValueError):
            return False
        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list) or not models:
            return False
        ids = {model.get("id") for model in models if isinstance(model, dict)}
        if expected_ids is None:
            return True
        return set(expected_ids) <= ids

    def app_server_handshake(
        self,
        args: list[str],
        timeout: int = 120,
        request: tuple[str, dict] | None = None,
        name: str = "app-server",
        binary: Path | None = None,
    ) -> dict:
        """Speak the real Codex stdio protocol and require an initialize response."""
        command = [str(binary), *args] if binary else [str(self.binary), "codex", *args]
        messages: queue.Queue = queue.Queue()
        transcript: list[str] = []
        diagnostics: list[str] = []
        proc = subprocess.Popen(
            command,
            cwd=self.cwd,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **process_group_options(),
        )

        def read_output():
            for line in proc.stdout:
                try:
                    message = json.loads(line)
                    messages.put(message)
                    transcript.append(self.redact(_without_models(message, line)))
                except ValueError:
                    transcript.append(self.redact(line))
                    if line.strip():
                        messages.put({"protocol_error": self.redact(line)})
            messages.put(None)

        def read_diagnostics():
            for line in proc.stderr:
                diagnostics.append(self.redact(line))

        reader = threading.Thread(target=read_output, daemon=True)
        stderr_reader = threading.Thread(target=read_diagnostics, daemon=True)
        reader.start()
        stderr_reader.start()
        try:

            def send(message):
                proc.stdin.write(json.dumps(message) + "\n")
                proc.stdin.flush()

            def wait_for_response(request_id, description):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    try:
                        message = messages.get(timeout=max(0.01, deadline - time.monotonic()))
                    except queue.Empty:
                        break
                    if message is None:
                        break
                    assert isinstance(message, dict), message
                    assert "protocol_error" not in message, (
                        "Non-JSON output on the app-server protocol stream: " + str(message)
                    )
                    if message.get("id") == request_id:
                        assert "error" not in message, message
                        assert isinstance(message.get("result"), dict), message
                        return message
                raise AssertionError(
                    f"No app-server {description} response:\n" + "".join(transcript)
                )

            send(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "ug-integration", "version": "1.0.0"}},
                }
            )
            initialized = wait_for_response(1, "initialize")
            assert initialized["result"].get("userAgent"), initialized
            send({"method": "initialized", "params": {}})
            if request is None:
                return initialized
            method, params = request
            send({"id": 2, "method": method, "params": params})
            return wait_for_response(2, method)
        finally:
            stop_process(proc)
            reader.join(timeout=5)
            stderr_reader.join(timeout=5)
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()
            self.record(
                f"{name}.json", {"argv": command, "stdout": transcript, "stderr": diagnostics}
            )

    def codex_model_ids(
        self, args: list[str], name: str = "codex-models", *, binary: Path | None = None
    ) -> list[str]:
        """Ask the real Codex app-server for the catalog its model picker uses."""
        response = self.app_server_handshake(
            args,
            request=(
                "model/list",
                {"cursor": None, "limit": 1000, "includeHidden": False},
            ),
            name=f"{name}-app-server",
            binary=binary,
        )
        result = response["result"]
        models = result.get("data")
        assert isinstance(models, list), f"Codex returned no model list: {type(models)}"
        assert result.get("nextCursor") is None, "Codex model catalog exceeded the test page size"
        ids = [model.get("model") for model in models if isinstance(model, dict)]
        invalid = [model for model in ids if not isinstance(model, str)]
        assert len(ids) == len(models) and not invalid, f"Invalid Codex model entries: {invalid!r}"
        self.record_models(name, ids)
        return ids
