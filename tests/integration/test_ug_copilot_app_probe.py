"""Temporary signed-out probe for the GitHub Copilot app lane on macOS and Windows.

Records what the journey's driver depends on before a real sign-in exists: the accessibility
trees, the app's home and database, where it looks for a stored token, and how ug's configure and
restart behave while the app is signed out. It uses an inert placeholder login, never a secret,
and is removed before review."""

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from utils.codex_desktop import configure_databricks_token_profile
from utils.copilot_app import (
    SIGN_IN_WALL,
    AppDesktop,
    install_pinned_app,
    installed_version,
    plugin_dir,
    restore_login,
)
from utils.evidence import fresh_id

pytestmark = [pytest.mark.live, pytest.mark.copilot, pytest.mark.copilot_app]


def _step(session, name, action):
    started = time.monotonic()
    try:
        value = action()
        outcome = {"ok": True, "value": value}
    except BaseException as error:  # noqa: BLE001 (a probe records every outcome and goes on)
        value = None
        outcome = {"ok": False, "error": repr(error)[-6000:]}
    outcome["seconds"] = round(time.monotonic() - started, 1)
    session.record(f"probe-{name}.json", outcome)
    return value


def _wait_tree(desktop, pattern, timeout):
    deadline = time.monotonic() + timeout
    while True:
        tree = desktop.tree()
        if any(re.search(pattern, label) for row in tree for label in row[1:] if label):
            return {"matched": pattern, "tree": tree}
        if time.monotonic() > deadline:
            return {"matched": None, "tree": tree}
        time.sleep(2)


def _database(home: Path):
    path = home / ".copilot/data.db"
    with sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30) as connection:
        tables = [row[0] for row in connection.execute("select name from sqlite_master")]
        result = {
            "user_version": connection.execute("pragma user_version").fetchone()[0],
            "tables": len(tables),
        }
        if "accounts" in tables:
            result["accounts_columns"] = [
                row[1] for row in connection.execute("pragma table_info(accounts)").fetchall()
            ]
            result["accounts"] = connection.execute("select count(*) from accounts").fetchone()[0]
        if "app_state" in tables:
            result["app_state_columns"] = [
                row[1] for row in connection.execute("pragma table_info(app_state)").fetchall()
            ]
            result["app_state_keys"] = [
                row[0] for row in connection.execute("select key from app_state").fetchall()
            ]
            result["update_rows"] = [
                [str(value)[:300] for value in row]
                for row in connection.execute(
                    "select * from app_state where key like '%update%'"
                ).fetchall()
            ]
        return result


def _wait_db(home: Path, timeout: float):
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        try:
            if "accounts" in str(_database(home)):
                return round(time.monotonic() - started, 1)
        except sqlite3.Error:
            pass
        time.sleep(2)
    return None


def _roots(home: Path):
    roots = [home / ".copilot"]
    if sys.platform == "win32":
        for name in ("LOCALAPPDATA", "APPDATA"):
            if os.environ.get(name):
                roots += [Path(os.environ[name]) / "com.github.githubapp"]
        roots += [home / "AppData"]
    else:
        roots += [
            home / "Library/Application Support/com.github.githubapp",
            home / "Library/Caches/com.github.githubapp",
            Path.home() / "Library/Application Support/com.github.githubapp",
        ]
    return roots


def _listing(home: Path):
    found = {}
    for root in _roots(home):
        if not root.is_dir():
            found[str(root)] = None
            continue
        entries = []
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if len(relative.parts) > 4 or "EBWebView" in relative.parts[:1]:
                continue
            size = path.stat().st_size if path.is_file() else None
            entries.append([relative.as_posix(), size])
        found[str(root)] = entries[:400]
    return found


def _log_lines(desktop, pattern=r"keyring|keychain|credential|account|token|sign|update|stag"):
    lines = desktop.log_path.read_text(errors="replace").splitlines()
    for root in _roots(desktop.home):
        for path in sorted(root.rglob("*")) if root.is_dir() else []:
            if path.is_file() and re.search(r"log", path.name, re.IGNORECASE):
                try:
                    lines += path.read_text(errors="replace").splitlines()[-2000:]
                except OSError:
                    continue
    picked = [line[:500] for line in lines if re.search(pattern, line, re.IGNORECASE)]
    return desktop.session.redact("\n".join(picked[-400:]))


def _search(desktop):
    """Every data.db and app log on the machine's user and work directories."""
    roots = [Path(os.environ.get("RUNNER_TEMP", desktop.home.parent))]
    roots += [Path("C:/Users")] if sys.platform == "win32" else [Path("/Users/runner")]
    roots += [Path(os.environ["TEMP"])] if os.environ.get("TEMP") else []
    found = []
    deadline = time.monotonic() + 120
    for root in roots:
        for directory, names, files in os.walk(root):
            if time.monotonic() > deadline:
                found.append("<deadline>")
                return found
            names[:] = [
                n for n in names if n not in ("EBWebView", "node_modules", ".git", "wheels")
            ]
            for name in files:
                if name.startswith("data.db") or re.match(
                    r"github-app.*\.log|.*copilot-app-log", name
                ):
                    path = Path(directory) / name
                    found.append([str(path), path.stat().st_size])
    return found


def _app_logs(paths, session):
    pattern = re.compile(
        r"keyring|keychain|credential|secret|auth|sign|account|token|restart|plugin|tray|close"
        r"|update|error",
        re.IGNORECASE,
    )
    out = {}
    for entry in paths:
        if isinstance(entry, list) and entry[0].endswith(".log"):
            lines = Path(entry[0]).read_text(errors="replace").splitlines()
            picked = [
                line[:400] for line in lines if pattern.search(line) and "AppTask" not in line
            ]
            out[entry[0]] = session.redact("\n".join(picked[:300]))
    return out


def _copilot_logs(desktop):
    logs = desktop.home / ".copilot/logs"
    return (
        {
            path.name: desktop.session.redact(path.read_text(errors="replace")[-6000:])
            for path in sorted(logs.glob("*"))
            if path.is_file()
        }
        if logs.is_dir()
        else None
    )


def _mac_env(pid: int):
    output = subprocess.run(
        ["/bin/ps", "-E", "-ww", "-o", "command=", "-p", str(pid)],
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout
    return {
        name: (re.search(rf"(?:^|\s){name}=(\S+)", output) or [None, None])[1]
        for name in ("HOME", "COPILOT_HOME", "UG_PROBE_VAR", "DATABRICKS_CONFIG_FILE")
    }


def _processes(desktop):
    pids = desktop.app_pids()
    result = {"pids": pids, "owner": desktop.owner_pid()}
    if sys.platform == "darwin":
        result["env"] = {str(pid): _mac_env(pid) for pid in pids}
    return result


def _launchd_probe(session):
    """What a LaunchServices launch (ug's restart on macOS) gives the app, with and without HOME
    set in the launchd user session."""

    def launchctl(*argv):
        return subprocess.run(
            ["/bin/launchctl", *argv], capture_output=True, text=True, timeout=30
        ).returncode

    def app_pids():
        listed = subprocess.run(
            ["/bin/ps", "-axo", "pid=,comm="], capture_output=True, text=True, timeout=30
        ).stdout
        return [
            int(line.split()[0])
            for line in listed.splitlines()
            if line.strip().endswith("GitHub Copilot.app/Contents/MacOS/github")
        ]

    results = {}
    for label, home in (("plain", None), ("home", str(session.home))):
        launchctl("setenv", "UG_PROBE_VAR", "1")
        if home:
            results[f"{label}-setenv-rc"] = launchctl("setenv", "HOME", home)
        try:
            subprocess.run(
                ["/usr/bin/open", "-b", "com.github.githubapp"], capture_output=True, timeout=60
            )
            deadline = time.monotonic() + 60
            while not app_pids() and time.monotonic() < deadline:
                time.sleep(2)
            time.sleep(5)
            results[label] = {str(pid): _mac_env(pid) for pid in app_pids()}
        finally:
            launchctl("unsetenv", "UG_PROBE_VAR")
            if home:
                launchctl("unsetenv", "HOME")
            for pid in app_pids():
                os.kill(pid, 15)
            deadline = time.monotonic() + 30
            while app_pids() and time.monotonic() < deadline:
                time.sleep(1)
    return results


def test_zz_probe_copilot_app_signed_out(live_session, workspace):
    """Scenario: a temporary probe of the app lane before a sign-in secret exists.

    Expected: nothing; it records the app's behavior for the journey's driver and always passes
    once every step was attempted. Removed before review.
    """
    session = live_session
    cache = os.environ.get("UG_INTEGRATION_COPILOT_APP_CACHE") or str(
        Path(os.environ["UG_INTEGRATION_RUN_DIR"]) / "copilot-app"
    )
    _step(session, "01-install", lambda: install_pinned_app(Path(cache)))
    session.env["RUST_LOG"] = "info,keyring_core=debug,keyring=debug,github_app_storage=debug"
    if sys.platform == "darwin":
        _step(session, "01b-launchd", lambda: _launchd_probe(session))
    with AppDesktop(session) as desktop:
        if sys.platform == "darwin":
            _step(
                session,
                "02-keychains",
                lambda: (
                    {
                        setting: desktop._security(setting, "-d", "user").stdout
                        for setting in ("default-keychain", "list-keychains")
                    }
                    | {
                        "real_home": subprocess.run(
                            ["/usr/bin/security", "default-keychain", "-d", "user"],
                            capture_output=True,
                            text=True,
                            timeout=30,
                        ).stdout,
                        "scratch_prefs": (
                            session.home / "Library/Preferences/com.apple.security.plist"
                        ).exists(),
                    }
                ),
            )
        _step(session, "03-launch", desktop.launch)
        _step(session, "04-wall", lambda: _wait_tree(desktop, SIGN_IN_WALL, 120))
        _step(session, "05-screenshot", lambda: desktop.screenshot("probe-wall"))
        _step(session, "06-processes", lambda: _processes(desktop))
        _step(
            session,
            "07a-wait-database",
            lambda: _wait_db(desktop.home, 120),
        )
        _step(session, "07-database", lambda: _database(desktop.home))
        _step(session, "08-listing", lambda: _listing(desktop.home))
        _step(session, "08b-logs", lambda: _log_lines(desktop))
        _step(session, "08c-copilot-logs", lambda: _copilot_logs(desktop))
        found = _step(session, "08d-search", lambda: _search(desktop)) or []
        _step(session, "08e-app-logs", lambda: _app_logs(found, session))
        _step(session, "09-quit", desktop.quit)

        account = str(uuid.UUID(bytes=os.urandom(16), version=4))
        placeholder = {
            "token": f"ugprobe{fresh_id()}notatoken",
            "account_id": account,
            "login": "ug-probe-login",
            "host": "github.com",
            "client_id": "ug-probe-client",
            "scope": "copilot",
        }
        _step(session, "10-restore", lambda: restore_login(desktop, placeholder))
        desktop.signed_in = False
        _step(session, "11-stored", lambda: desktop.stored_token(account))
        _step(session, "12-launch-restored", desktop.launch)
        _step(session, "13-restored-tree", lambda: _wait_tree(desktop, r"^Continue as @", 60))
        _step(session, "14-restored-screenshot", lambda: desktop.screenshot("probe-restored"))
        _step(session, "15-restored-logs", lambda: _log_lines(desktop))
        _step(session, "16-restored-database", lambda: _database(desktop.home))
        if sys.platform == "darwin":
            _step(
                session,
                "17-security-agent",
                lambda: (
                    subprocess.run(
                        ["/usr/bin/pgrep", "-l", "SecurityAgent"],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    ).stdout
                ),
            )
        _step(session, "17b-listing", lambda: _listing(desktop.home))
        _step(session, "18-quit", desktop.quit)

        def forget():
            with sqlite3.connect(desktop.home / ".copilot/data.db", timeout=30) as connection:
                connection.execute("delete from accounts where id = ?", (account,))
            if sys.platform == "win32":
                from utils.copilot_app import _windows_credential

                _windows_credential(desktop.credential)
            else:
                desktop._security(
                    "delete-generic-password",
                    "-s",
                    "github-copilot-app",
                    "-a",
                    account,
                    str(desktop.keychain),
                )

        _step(session, "19-forget", forget)
        _step(session, "20-launch-signed-out", desktop.launch)
        _step(session, "21-wall-again", lambda: _wait_tree(desktop, SIGN_IN_WALL, 120))

        def configure():
            profile = configure_databricks_token_profile(session, workspace, "copilot-app-probe")
            result = session.run(
                "configure",
                "--agents",
                "copilot",
                "--profile",
                profile,
                "--use-pat",
                "--skip-validate",
                "--skip-upgrade",
                "--disable-databricks-ai-tools",
                timeout=300,
                ok=False,
            )
            return {"returncode": result.returncode, "stdout": result.stdout[-6000:]}

        _step(session, "22-configure", configure)

        def graceful():
            pids = desktop.app_pids()
            if sys.platform == "win32":
                for pid in pids:
                    subprocess.run(["taskkill", "/PID", str(pid)], capture_output=True, timeout=30)
            else:
                subprocess.run(
                    ["/usr/bin/osascript", "-e", 'quit app id "com.github.githubapp"'],
                    capture_output=True,
                    timeout=30,
                )
            time.sleep(15)
            return {"before": pids, "after": desktop.app_pids()}

        _step(session, "22b-graceful-quit", graceful)
        _step(session, "23-quit", desktop.quit)
        reopened = _step(session, "24-reopen", desktop.launch)

        def restart():
            deadline = time.monotonic() + 150
            log = None
            while time.monotonic() < deadline:
                try:
                    log = plugin_dir(session) / "app-restart.log"
                except AssertionError:
                    log = None
                if log and log.is_file() and "relaunched" in log.read_text():
                    break
                time.sleep(3)
            time.sleep(10)
            return {
                "reopened": reopened,
                "log": log.read_text() if log and log.is_file() else None,
                "processes": _processes(desktop),
            }

        _step(session, "25-restart", restart)
        _step(session, "26-tree-after-restart", lambda: _wait_tree(desktop, SIGN_IN_WALL, 60))
        _step(session, "27-status", lambda: session.run("status", timeout=120, ok=False).stdout)
        _step(session, "28-logs", lambda: _log_lines(desktop, r"restart|plugin|extension|ucode"))
        _step(session, "28b-listing", lambda: _listing(desktop.home))
        found = _step(session, "28d-search", lambda: _search(desktop)) or []
        _step(session, "28e-app-logs", lambda: _app_logs(found, session))
        _step(session, "28c-version", installed_version)
        _step(session, "29-quit", desktop.quit)

    session.record("probe-done.json", json.dumps({"platform": sys.platform}))
