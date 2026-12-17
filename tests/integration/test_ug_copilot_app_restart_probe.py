"""Temporary probe of ug's restart of the signed-out GitHub Copilot app on macOS and Windows: the
outcome, the new pid, and which of the old app's child processes outlive it. Removed before
review."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from utils.copilot_app import SIGN_IN_WALL, AppDesktop, _wait_until, install_pinned_app

pytestmark = [pytest.mark.live, pytest.mark.copilot, pytest.mark.copilot_app]


def _processes() -> dict[int, tuple[int, str]]:
    if sys.platform == "win32":
        script = (
            "Get-CimInstance Win32_Process | ForEach-Object "
            '{ "$($_.ProcessId)`t$($_.ParentProcessId)`t$($_.Name)" }'
        )
        argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]
        separator = "\t"
    else:
        argv = ["/bin/ps", "-axo", "pid=,ppid=,comm="]
        separator = None
    listed = subprocess.run(argv, capture_output=True, text=True, timeout=60).stdout
    table = {}
    for line in listed.splitlines():
        fields = line.strip().split(separator, 2)
        if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
            table[int(fields[0])] = (int(fields[1]), fields[2].strip())
    return table


def _descendants(table, root: int) -> dict[int, str]:
    found = {root: table.get(root, (0, "?"))[1]}
    grew = True
    while grew:
        grew = False
        for pid, (ppid, name) in table.items():
            if ppid in found and pid not in found:
                found[pid] = name
                grew = True
    return found


def test_zz_probe_ug_restart_of_the_signed_out_app(live_session):
    """Scenario: the signed-out app is open and `ug copilot-app-restart` gets the target ug's
    plugin would hand it.

    Expected: the helper logs relaunched, the app's pid changes and the relaunched app shows its
    sign-in wall. Records which of the old app's processes outlive it."""
    session = live_session
    cache = os.environ.get("UG_INTEGRATION_COPILOT_APP_CACHE") or str(
        Path(os.environ["UG_INTEGRATION_RUN_DIR"]) / "copilot-app"
    )
    install_pinned_app(Path(cache))
    with AppDesktop(session) as desktop:
        desktop.launch()
        desktop.wait("button", SIGN_IN_WALL, 120)
        time.sleep(20)
        pid = desktop.owner_pid() or desktop.ui_pid()
        tree = _descendants(_processes(), pid)
        app = "com.github.githubapp" if sys.platform == "darwin" else str(desktop.executable)
        log = session.home / "probe-app-restart.log"
        target = {
            "platform": sys.platform,
            "pid": pid,
            "app": app,
            "home": session.env.get("COPILOT_HOME") or str(desktop.home / ".copilot"),
            "log": str(log),
        }
        # The test launched the app, so it reaps the quit app, as the journey's polls do.
        done = threading.Event()

        def reap():
            while not done.wait(0.5):
                desktop.alive(pid)

        reaper = threading.Thread(target=reap, daemon=True)
        reaper.start()
        started = time.monotonic()
        try:
            session.run("copilot-app-restart", json.dumps(target), timeout=300)
        finally:
            done.set()
            reaper.join()
        seconds = round(time.monotonic() - started, 1)
        outcome = log.read_text().strip() if log.is_file() else None
        relaunched = _wait_until(lambda: (p := desktop.owner_pid()) and p != pid and p, 90)
        time.sleep(10)
        after = _processes()
        survivors = {p: name for p, name in tree.items() if p in after and after[p][1] == name}
        wall = None
        if relaunched:
            try:
                desktop.wait("button", SIGN_IN_WALL, 120)
                wall = True
            except BaseException as error:  # noqa: BLE001 (a probe records every outcome)
                wall = repr(error)[-2000:]
        result = {
            "outcome": outcome,
            "seconds": seconds,
            "old_pid": pid,
            "old_tree": tree,
            "new_pid": relaunched,
            "new_tree": _descendants(after, relaunched) if relaunched else None,
            "survivors_of_old_tree": survivors,
            "wall_after_restart": wall,
        }
        session.record("probe-restart.json", result)
        print(json.dumps(result, indent=2))
        assert outcome and outcome.endswith("relaunched"), result
        assert relaunched, result
        assert wall is True, result
