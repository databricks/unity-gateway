"""Subprocess, redaction and Sandbox-ledger helpers; drives installed ug and databricks only."""

from __future__ import annotations

import configparser
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

SANDBOX_NAME_PREFIX = "ug-cloud"
# A launch that created a Sandbox prints its ID on its own stderr line.
_REPORTED_SANDBOX = re.compile(r"^Sandbox: ([A-Za-z0-9][A-Za-z0-9_-]*)\s*$", re.MULTILINE)
# A create that timed out names the unique Sandbox it may still have made.
_TIMED_OUT_NAME = re.compile(r"no Sandbox named (\S+) is visible")
_KEPT_ENV = (
    "PATH",
    "LANG",
    "LC_ALL",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "XDG_RUNTIME_DIR",
)
_SECRET = re.compile(
    r"(dapi[0-9a-f]{8,}|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]*|(?i:bearer)\s+[\w.~+/=-]{8,})"
)
_URL = re.compile(r"https?://[^\s\"'<>)]+")


def redact(text: str) -> str:
    """Hide tokens and workspace hosts before text reaches an assertion message or the PR."""
    return _URL.sub("<url>", _SECRET.sub("<redacted>", text))


def fresh_token() -> str:
    """Short random value: models drop characters when copying longer ones into tool calls."""
    return secrets.token_hex(3)


@dataclass
class Run:
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str
    seconds: float
    stderr_path: Path

    def tail(self, limit: int = 1500) -> str:
        return redact(
            f"exit {self.returncode}\nstdout:\n{self.stdout[-limit:]}\nstderr:\n{self.stderr[-limit:]}"
        )


def cloud_environment(home: Path, profile: str, source_config: Path) -> dict[str, str]:
    """A fresh HOME that holds only the named profile.

    Isolating HOME keeps the developer's ug state, resume pointers and other profiles out of the
    launch, while the OAuth token cache stays reachable so the profile can authenticate.
    """
    parser = configparser.RawConfigParser()
    parser.read(source_config)
    if not parser.has_section(profile):
        raise RuntimeError(f"Databricks CLI profile {profile!r} is not in {source_config}.")
    trimmed = configparser.RawConfigParser()
    for section in ("__settings__", profile):
        if parser.has_section(section):
            trimmed.add_section(section)
            for key, value in parser.items(section):
                trimmed.set(section, key, value)
    config = home / ".databrickscfg"
    with config.open("w") as handle:
        trimmed.write(handle)
    config.chmod(0o600)
    real_home = Path(os.path.expanduser("~"))
    # The OAuth token cache, and on hosts where `databricks` is a launcher shim, the cached CLI
    # binary and its certificate: without them the isolated HOME could not run the CLI at all.
    for relative in (".databricks", ".dbcert", ".cache/dbexec"):
        source, link = real_home / relative, home / relative
        if source.exists() and not link.exists():
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(source)
    env = {key: os.environ[key] for key in _KEPT_ENV if key in os.environ}
    env.update(
        {
            "HOME": str(home),
            "DATABRICKS_CONFIG_FILE": str(config),
            "NO_COLOR": "1",
            "TERM": "dumb",
            "COLUMNS": "200",
            "UG_CLOUD_TIMING": "1",
        }
    )
    return env


def run_command(
    argv: list[str],
    env: dict[str, str],
    stderr_dir: Path,
    *,
    timeout: float,
    stdin: str = "",
) -> Run:
    """Run one command in its own process group, with stderr kept in a file the ledger can scan.

    The file survives a timeout or Ctrl-C, so a Sandbox the launch reported is still found and
    deleted when the process never got to print its own cleanup.
    """
    stderr_dir.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w+", dir=stderr_dir, prefix="stderr-", suffix=".log", delete=False
    )
    started = time.monotonic()
    proc = subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=handle,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, _ = proc.communicate(stdin, timeout=timeout)
    except BaseException as exc:
        # SIGTERM first: ug deletes the Sandbox it created when it is terminated.
        _signal_group(proc, signal.SIGTERM)
        try:
            proc.communicate(timeout=90)
        except subprocess.TimeoutExpired:
            _signal_group(proc, signal.SIGKILL)
            proc.communicate()
        if isinstance(exc, subprocess.TimeoutExpired):
            handle.seek(0)
            raise AssertionError(
                f"timed out after {timeout:.0f}s: {argv[:4]}\n{redact(handle.read()[-1500:])}"
            ) from None
        raise
    finally:
        handle.close()
    return Run(
        argv,
        proc.returncode,
        stdout,
        Path(handle.name).read_text(errors="replace"),
        time.monotonic() - started,
        Path(handle.name),
    )


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass


def sandbox_short_id(row: dict) -> str | None:
    name = row.get("name")
    if isinstance(name, str) and name.startswith("sandboxes/"):
        return name.removeprefix("sandboxes/")
    return None


@dataclass
class SandboxLedger:
    """Tracks Sandboxes this run owns, and removes only those at the end.

    A Sandbox is owned when this run created it through the CLI, or a launch reported it on
    stderr without `--id`. Anything else that appears under the launcher's name prefix could
    belong to a concurrent launch, so it is reported and left alone.
    """

    profile: str
    env: dict[str, str]
    stderr_dir: Path
    before: dict[str, str] = field(default_factory=dict)
    owned: set[str] = field(default_factory=set)
    owned_names: set[str] = field(default_factory=set)

    def databricks(self, *args: str, timeout: float = 120) -> Run:
        # The profile must precede `--`, or `sandbox ssh` would hand it to the remote command.
        split = args.index("--") if "--" in args else len(args)
        binary = shutil.which("databricks", path=self.env.get("PATH"))
        assert binary, "Install the Databricks CLI (1.29.0 or newer) before running these tests."
        argv = [binary, *args[:split], "-p", self.profile, *args[split:]]
        return run_command(argv, self.env, self.stderr_dir, timeout=timeout)

    def listing(self) -> dict[str, str]:
        """Live Sandboxes as {ID: display name}."""
        result = self.databricks("sandbox", "list", "--json")
        assert result.returncode == 0, f"sandbox list failed: {result.tail()}"
        rows = json.loads(result.stdout or "null") or []
        return {sid: row.get("display_name", "") for row in rows if (sid := sandbox_short_id(row))}

    def snapshot(self) -> None:
        self.before = self.listing()

    def create(self, name: str) -> str:
        """Create a Sandbox with the CLI under `name`, and own it even if the call fails midway."""
        self.owned_names.add(name)
        result = self.databricks("sandbox", "create", "--name", name, "--json", timeout=420)
        assert result.returncode == 0, f"sandbox create failed: {result.tail()}"
        sid = sandbox_short_id(json.loads(result.stdout))
        assert sid, "sandbox create returned no Sandbox name"
        self.owned.add(sid)
        return sid

    def _claim_from_logs(self) -> None:
        for path in self.stderr_dir.glob("stderr-*.log"):
            text = path.read_text(errors="replace")
            self.owned.update(_REPORTED_SANDBOX.findall(text))
            self.owned_names.update(_TIMED_OUT_NAME.findall(text))

    def cleanup(self) -> list[str]:
        """Delete every owned Sandbox still present; return problems to fail the session with."""
        problems: list[str] = []
        self._claim_from_logs()
        try:
            live = self.listing()
        except AssertionError as exc:
            return [f"could not list Sandboxes for cleanup: {exc}"]
        owned = (self.owned & live.keys()) | {
            sid for sid, name in live.items() if name in self.owned_names
        }
        for sid in sorted(owned):
            result = self.databricks("sandbox", "delete", sid, "--auto-approve")
            if result.returncode != 0:
                problems.append(f"could not delete Sandbox {sid}: {result.tail(500)}")
        try:
            remaining = self.listing()
        except AssertionError as exc:
            return [*problems, f"could not verify cleanup: {exc}"]
        leaked = sorted(owned & remaining.keys())
        if leaked:
            problems.append(f"Sandboxes still present after cleanup: {', '.join(leaked)}")
        stray = sorted(
            sid
            for sid, name in remaining.items()
            if sid not in self.before
            and sid not in self.owned
            and name.startswith(SANDBOX_NAME_PREFIX)
        )
        if stray:
            # Not ours to delete: another launch in this workspace may own them.
            problems.append(
                "new ug-cloud Sandboxes this run did not report, not deleted: " + ", ".join(stray)
            )
        return problems
