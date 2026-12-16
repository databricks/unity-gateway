"""Drive the GitHub Copilot desktop app on Linux: the pinned build, a private desktop session with
an unlocked keyring, a restored GitHub sign-in, and AT-SPI and xdotool input."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import select
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from .evidence import agent_sessions
from .harness import process_group_options, stop_process

PINNED_VERSION = "1.7.0"
PINNED_SHA256 = "aabaabfda84c065174be5f8cfdfd6be89af8a676868cad4e5750989dd1c26beb"
DEB_URL = (
    f"https://github.com/github/app/releases/download/v{PINNED_VERSION}/"
    "GitHub-Copilot-linux-x64.deb"
)
APP = Path("/usr/bin/github")
SYSTEM_PYTHON = Path("/usr/bin/python3")
ATSPI_CLIENT = Path(__file__).with_name("copilot_app_atspi.py")
KEYRING_SERVICE = "github-copilot-app"
LOGIN_FIELDS = ("token", "account_id", "login", "host", "client_id", "scope")
DESKTOP_TOOLS = (
    "Xvfb",
    "openbox",
    "dbus-daemon",
    "gnome-keyring-daemon",
    "secret-tool",
    "xdotool",
    "import",
    "convert",
    "dpkg-query",
)
APP_LABEL_SUFFIX = " (Databricks)"
STEP_TIMEOUT_S = 60
# The sidebar footer that shows the signed-in account's avatar and name.
ACCOUNT_LANDMARK = r"^User profile and settings$"
# AT-SPI screen boxes are a few pixels off the window under openbox.
REDACT_PAD = 24
POLL_S = 0.5


def parse_login(raw: str) -> dict[str, str]:
    """The captured app sign-in: the GitHub OAuth token and the account row the app keeps for it."""
    try:
        login = json.loads(raw)
    except ValueError:
        login = None
    if not isinstance(login, dict) or any(
        not isinstance(login.get(field), str) or not login[field].strip() for field in LOGIN_FIELDS
    ):
        raise AssertionError(
            "UG_INTEGRATION_COPILOT_APP_LOGIN must be a JSON object with the string fields "
            + ", ".join(LOGIN_FIELDS)
        )
    return {field: login[field].strip() for field in LOGIN_FIELDS}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def installed_version() -> str | None:
    result = subprocess.run(
        ["dpkg-query", "-W", "-f=${Version}", "github"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def install_pinned_app(cache: Path) -> dict:
    """Install the pinned app package, downloaded once into ``cache`` under its digest."""
    cache.mkdir(parents=True, exist_ok=True)
    deb = cache / f"{PINNED_SHA256}.deb"
    downloaded = False
    if not deb.is_file():
        partial = cache / f"{PINNED_SHA256}.part"
        with urllib.request.urlopen(DEB_URL, timeout=60) as response, partial.open("wb") as out:
            shutil.copyfileobj(response, out, 1 << 20)
        partial.replace(deb)
        downloaded = True
    digest = _sha256(deb)
    assert digest == PINNED_SHA256, f"{deb} has sha256 {digest}, not the pinned {PINNED_SHA256}"
    before = installed_version()
    if before != PINNED_VERSION:
        sudo = shutil.which("sudo")
        assert sudo, "Installing the pinned GitHub Copilot app needs sudo"
        result = subprocess.run(
            [sudo, "-n", "apt-get", "install", "-y", "--allow-downgrades", str(deb)],
            env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=900,
        )
        assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
    version = installed_version()
    assert version == PINNED_VERSION, f"The installed app is {version}, not {PINNED_VERSION}"
    return {"version": version, "sha256": digest, "downloaded": downloaded, "before": before}


def _environ(pid: int) -> list[bytes]:
    try:
        return Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return []


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"


def home_processes(home: Path) -> list[int]:
    """Every live process started with ``home`` as HOME, including ones that left our group."""
    marker = f"HOME={home}".encode()
    return [
        int(entry.name)
        for entry in Path("/proc").iterdir()
        if entry.name.isdigit()
        and int(entry.name) != os.getpid()
        and marker in _environ(int(entry.name))
        and _alive(int(entry.name))
    ]


def _wait_until(check, timeout: float):
    deadline = time.monotonic() + timeout
    while True:
        if value := check():
            return value
        if time.monotonic() >= deadline:
            return None
        time.sleep(POLL_S)


class AppDesktop:
    """A private X display, window manager, D-Bus session and unlocked keyring for the app, and
    the AT-SPI and xdotool input that drives it."""

    def __init__(self, session):
        self.session = session
        self.home = session.home
        self.runtime = session.home.parent / "xdg-runtime"
        self.log_path = session.home.parent / "copilot-app.log"
        self.procs: list[subprocess.Popen] = []
        self.launched: list[subprocess.Popen] = []
        self.actions: list[str] = []
        # Screens before onboarding show the GitHub account, so screenshots wait for the composer.
        self.screenshots = False
        self.shots = 0
        self.account = ""

    def __enter__(self):
        missing = [tool for tool in DESKTOP_TOOLS if not shutil.which(tool)]
        assert not missing, f"The desktop session needs these tools: {', '.join(missing)}"
        assert SYSTEM_PYTHON.is_file(), f"{SYSTEM_PYTHON} (with python3-gi) is missing"
        try:
            self.runtime.mkdir(mode=0o700)
            self.session.env.pop("DBUS_SESSION_BUS_ADDRESS", None)
            self.session.env["XDG_RUNTIME_DIR"] = str(self.runtime)
            self.session.env["DISPLAY"] = self._read_fd(
                [shutil.which("Xvfb"), "-screen", "0", "1600x1000x24", "-nolisten", "tcp"],
                "-displayfd",
                lambda line: f":{line}" if line.isdigit() else "",
            )
            self.session.env["DBUS_SESSION_BUS_ADDRESS"] = self._read_fd(
                [shutil.which("dbus-daemon"), "--session", "--nofork", "--nopidfile"],
                "--print-address=",
                lambda line: line if line.startswith("unix:") else "",
            )
            self.procs.append(self._popen([shutil.which("openbox")]))
            # An empty password, given as a newline, creates and unlocks the login collection.
            keyring = subprocess.run(
                [shutil.which("gnome-keyring-daemon"), "--unlock", "--components=secrets"],
                input="\n",
                env=self.session.env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert keyring.returncode == 0, keyring.stderr
            self.log = self.log_path.open("a")
        except BaseException:
            self._stop()
            raise
        return self

    def __exit__(self, kind, value, traceback):
        try:
            if kind is not None:
                self.screenshot("failure")
        finally:
            self.session.record("copilot-app-actions.json", self.actions)
            self._stop()

    def _popen(self, argv, **options) -> subprocess.Popen:
        return subprocess.Popen(
            argv,
            env=self.session.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **process_group_options(),
            **options,
        )

    def _read_fd(self, argv, flag: str, parse) -> str:
        """Start a server that reports its address on a pipe, and return the parsed address."""
        read, write = os.pipe()
        option = f"{flag}{write}" if flag.endswith("=") else None
        argv = [*argv, option] if option else [*argv, flag, str(write)]
        self.procs.append(self._popen(argv, pass_fds=(write,)))
        os.close(write)
        with os.fdopen(read) as pipe:
            ready, _, _ = select.select([pipe], [], [], STEP_TIMEOUT_S)
            value = parse(pipe.readline().strip()) if ready else ""
        assert value, f"{Path(argv[0]).name} reported no address within {STEP_TIMEOUT_S}s"
        return value

    def _stop(self) -> None:
        with contextlib.suppress(Exception):
            self.quit()
        for proc in [*self.launched, *reversed(self.procs)]:
            with contextlib.suppress(Exception):
                stop_process(proc)
        # The app ug relaunched and the keyring daemon run in their own sessions.
        for pid in home_processes(self.home):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        self._unmount_runtime()
        if log := getattr(self, "log", None):
            log.close()
            text = self.session.redact(self.log_path.read_text(errors="replace"))
            self.session.record("copilot-app-log.json", {"log": text[-20000:]})

    def _unmount_runtime(self) -> None:
        # The app's document portal mounts a FUSE filesystem in the runtime directory. Its daemon
        # is killed above, and the dead mount would break removing the case directory.
        fusermount = shutil.which("fusermount3") or shutil.which("fusermount")
        if not fusermount:
            return
        roots = {str(self.runtime), str(self.runtime.resolve())}
        try:
            mounts = Path("/proc/self/mounts").read_text().splitlines()
        except OSError:
            return
        for line in mounts:
            point = line.split()[1].encode().decode("unicode_escape")
            if any(point == root or point.startswith(root + "/") for root in roots):
                subprocess.run(
                    [fusermount, "-u", "-z", point],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=30,
                )

    # The app

    def launch(self) -> int:
        self.actions.append("launch the app")
        proc = subprocess.Popen(
            [str(APP)],
            cwd=self.home,
            env=self.session.env,
            stdin=subprocess.DEVNULL,
            stdout=self.log,
            stderr=subprocess.STDOUT,
            **process_group_options(),
        )
        self.launched.append(proc)
        # ug's restart waits for the pid it signals to exit, which an unreaped child never does.
        threading.Thread(target=proc.wait, daemon=True).start()
        return proc.pid

    def app_pids(self) -> list[int]:
        pids = []
        for pid in home_processes(self.home):
            with contextlib.suppress(OSError):
                if os.readlink(f"/proc/{pid}/exe") == str(APP):
                    pids.append(pid)
        return pids

    def owner_pid(self) -> int | None:
        """The pid the running app wrote, if that process is alive."""
        try:
            pid = int((self.home / ".copilot/run/app-owner.pid").read_text().split()[0])
        except (OSError, ValueError, IndexError):
            return None
        return pid if _alive(pid) else None

    def quit(self) -> None:
        """Quit the app the way ug's restart does, and wait until no app process is left."""
        pids = self.app_pids()
        if not pids:
            return
        self.actions.append(f"quit the app (SIGTERM {pids})")
        for pid in pids:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM)
        for proc in self.launched:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=0)
        gone = _wait_until(lambda: not self.app_pids() and all(not _alive(p) for p in pids), 30)
        assert gone, f"The app did not exit within 30s: {self.app_pids()}"

    # AT-SPI and xdotool input

    def _atspi(self, request: dict):
        try:
            result = subprocess.run(
                [str(SYSTEM_PYTHON), "-I", str(ATSPI_CLIENT), json.dumps(request)],
                env=self.session.env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except subprocess.TimeoutExpired as error:
            raise AssertionError(f"The AT-SPI client hung for 60s on {request['op']}") from error
        if result.returncode not in (0, 3, 4):
            raise AssertionError(
                f"The AT-SPI client failed ({result.returncode}): "
                + self.session.redact(result.stderr[-4000:])
            )
        return result.returncode, json.loads(result.stdout)

    def find(self, role: str, name: str, *, showing: bool = False) -> list[dict]:
        return self._atspi({"op": "find", "role": role, "name": name, "showing": showing})[1]

    def poll(self, role: str, name: str, timeout: float, *, showing: bool = False) -> list[dict]:
        return _wait_until(lambda: self.find(role, name, showing=showing), timeout) or []

    def fail(self, message: str):
        """Record the accessibility tree and a screenshot, then fail with ``message``."""
        # Element names can carry the signed-in account, and the failure text reaches the job log.
        message = self.session.redact(message)
        try:
            tree = self._atspi({"op": "tree"})[1]
        except AssertionError as error:
            tree = str(error)
        self.session.record(
            f"copilot-app-tree-{len(self.actions)}.json", {"failure": message, "tree": tree}
        )
        self.screenshot("failure-" + str(len(self.actions)))
        raise AssertionError(message)

    def wait(
        self, role: str, name: str, timeout: float = STEP_TIMEOUT_S, *, showing: bool = False
    ) -> list[dict]:
        found = self.poll(role, name, timeout, showing=showing)
        if not found:
            self.fail(f"The app never showed a {role} matching {name!r} within {timeout}s")
        return found

    def press(
        self, role: str, name: str, timeout: float = STEP_TIMEOUT_S, *, showing: bool = False
    ) -> dict:
        """Press the first matching element with its own accessible action, a trusted click."""
        self.wait(role, name, timeout, showing=showing)
        code, result = self._atspi({"op": "press", "role": role, "name": name, "showing": showing})
        if code:
            self.fail(f"Pressing the {role} {name!r} failed: {result}")
        self.actions.append(f"press {role} {result['name']!r}")
        return result

    def focus(self, role: str, name: str, *, showing: bool = False) -> None:
        self.wait(role, name, showing=showing)
        code, result = self._atspi({"op": "focus", "role": role, "name": name, "showing": showing})
        if code:
            self.fail(f"Focusing the {role} {name!r} failed: {result}")
        self.actions.append(f"focus {role} {result['name']!r}")

    def _xdotool(self, *args: str) -> None:
        subprocess.run(
            [shutil.which("xdotool"), *args],
            env=self.session.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=60,
        )

    def type_text(self, text: str) -> None:
        self.actions.append(f"type {text!r}")
        self._xdotool("type", "--delay", "15", "--", text)

    def key(self, *keys: str) -> None:
        self.actions.append(f"key {' '.join(keys)}")
        self._xdotool("key", *keys)

    def screenshot(self, name: str) -> None:
        """Save the screen with every element that shows the signed-in account painted over. A
        screen whose account footer can't be found is not saved."""
        if not self.screenshots or "DISPLAY" not in self.session.env:
            return
        self.shots += 1
        path = self.session.artifacts / f"copilot-app-{self.shots:02d}-{name}.png"
        try:
            boxes = self._atspi({"op": "extents", "name": ACCOUNT_LANDMARK, "showing": True})[1]
            if not boxes:
                return
            if self.account:
                boxes += self._atspi(
                    {"op": "extents", "name": re.escape(self.account), "showing": True}
                )[1]
            draw = []
            for x, y, width, height in boxes:
                left, top = x - REDACT_PAD, y - REDACT_PAD
                right, bottom = x + width + REDACT_PAD, y + height + REDACT_PAD
                draw += ["-draw", f"rectangle {left},{top} {right},{bottom}"]
            for argv in (
                [shutil.which("import"), "-window", "root", str(path)],
                [shutil.which("convert"), str(path), "-fill", "black", *draw, str(path)],
            ):
                subprocess.run(
                    argv,
                    env=self.session.env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    check=True,
                    timeout=30,
                )
        except Exception:
            path.unlink(missing_ok=True)


def restore_login(desktop: AppDesktop, login: dict[str, str]) -> None:
    """Sign the app in with a captured login: its keyring item and its account row.

    The app creates and migrates its own database on a first, signed-out launch; the restore then
    adds only what a device-flow sign-in stores for the account. Onboarding is not seeded."""
    desktop.launch()
    desktop.wait("push button", r"^Sign in to GitHub", 120)
    desktop.quit()
    database = desktop.home / ".copilot/data.db"
    assert database.is_file(), "The signed-out app created no data.db"
    account = login["account_id"]
    stored = subprocess.run(
        [
            shutil.which("secret-tool"),
            "store",
            f"--label=keyring:{account}@{KEYRING_SERVICE}",
            "service",
            KEYRING_SERVICE,
            "username",
            account,
        ],
        input=login["token"],
        env=desktop.session.env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert stored.returncode == 0, desktop.session.redact(stored.stderr)
    settings = {"tokenType": "bearer", "scope": login["scope"], "clientId": login["client_id"]}
    with contextlib.closing(sqlite3.connect(database, timeout=30)) as connection, connection:
        connection.execute(
            "insert into accounts (id, login, host, kind, is_default, settings_json) "
            "values (?, ?, ?, 'github', 1, ?)",
            (account, login["login"], login["host"], json.dumps(settings)),
        )
    desktop.account = login["login"]
    desktop.actions.append("restored the captured sign-in")


def finish_onboarding(desktop: AppDesktop) -> None:
    """Continue as the signed-in account, skip connecting a folder, and wait for the composer."""
    desktop.press("push button", r"^Continue as @", 120)
    desktop.press("push button", r"^Skip$")
    desktop.wait("entry", r"^Message$", showing=True)
    desktop.screenshots = True


def plugin_dir(session) -> Path:
    found = sorted((session.home / ".ucode/copilot-app-plugin/plugins").glob("*/extensions/*"))
    assert len(found) == 1, found
    return found[0]


def app_rows(session) -> dict[str, str]:
    """The picker label of each Databricks row ug's plugin adds, by its gateway model."""
    config = json.loads((plugin_dir(session) / "config.json").read_text())
    return {
        model["wireModel"]: model["displayName"]
        for provider in config["app"]["providers"]
        for model in provider["models"]
    }


def wait_for_restart(desktop: AppDesktop, reopened: int, timeout: float = 240) -> int:
    """Wait for ug's plugin to restart the app once, and return the relaunched app's pid."""
    log = plugin_dir(desktop.session) / "app-restart.log"

    def relaunched():
        pid = desktop.owner_pid()
        text = log.read_text() if log.is_file() else ""
        return pid if pid and pid != reopened and "relaunched" in text else None

    pid = _wait_until(relaunched, timeout)
    restart_log = log.read_text() if log.is_file() else None
    desktop.session.record("copilot-app-restart.json", {"log": restart_log, "pid": pid})
    if not pid:
        desktop.fail(f"ug's plugin did not restart the app within {timeout}s: {restart_log!r}")
    desktop.actions.append(f"ug restarted the app ({reopened} -> {pid})")
    return pid


def row_label(row: dict) -> str:
    """A picker row's model label, without the provider name the app appends after a comma."""
    head, comma, _ = row["name"].rpartition(", ")
    return head if comma and head.endswith(APP_LABEL_SUFFIX) else row["name"]


def open_model_rows(
    desktop: AppDesktop, rows: str = r"\(Databricks\)(, [^,]+)?$", *, empty: bool = False
) -> list[dict]:
    """Open the composer's Model submenu and return its rows once one matches ``rows``, or no
    rows when ``empty`` and the submenu says it has no models.

    A press right after a pick can land while the last menu is still closing, so the menu is
    opened again then."""

    def listed():
        found = desktop.find("radio menu item", rows)
        if found or not empty:
            return found
        return desktop.find("menu item", r"^No models available$")

    for _ in range(4):
        desktop.press("combo box", r"model and reasoning$", showing=True)
        if not desktop.poll("menu item", r"^Model, ", 3):
            continue
        desktop.press("menu item", r"^Model, ")
        if _wait_until(listed, 5):
            return desktop.find("radio menu item", r".")
    desktop.fail("The model picker never listed its Model submenu")
    raise AssertionError  # unreachable


def pick_model(desktop: AppDesktop, label: str) -> None:
    """Pick the picker row named ``label`` in a new chat and wait for the chip to show it."""
    desktop.press("push button", r"^New$")
    desktop.wait("entry", r"^Message$", showing=True)
    rows = open_model_rows(desktop)
    desktop.session.record(f"copilot-app-rows-{len(desktop.actions)}.json", rows)
    row = next((row for row in rows if row_label(row) == label), None)
    if row is None:
        desktop.fail(f"The picker has no row {label!r}")
    # A new chat starts on the last model used, and pressing a checked row returns it to Default.
    if "checked" in row["states"]:
        desktop.key("Escape", "Escape")
    else:
        desktop.press("radio menu item", f"^{re.escape(label)}(, [^,]+)?$")
    model = label.removesuffix(APP_LABEL_SUFFIX)
    if not _wait_until(
        lambda: any(
            model in chip["name"]
            for chip in desktop.find("combo box", r"model and reasoning$", showing=True)
        ),
        10,
    ):
        desktop.fail(f"The composer never showed {model!r} as its model")


def send(desktop: AppDesktop, prompt: str, expect: str, timeout: float = 180) -> str:
    """Type ``prompt`` into the composer, send it with Return, and return the turn's reply headings
    once one shows ``expect``, or the headings it showed by ``timeout``.

    The model can say something before a tool call, such as renaming the chat, and answer after."""
    before = len(desktop.find("heading", r"^Copilot said: "))
    desktop.focus("entry", r"^Message$", showing=True)
    desktop.type_text(prompt)
    desktop.key("Return")
    replies: list[str] = []

    def answered():
        replies[:] = [row["name"] for row in desktop.find("heading", r"^Copilot said: ")[before:]]
        return any(expect in reply for reply in replies)

    _wait_until(answered, timeout)
    if not replies:
        desktop.fail(f"The app showed no reply within {timeout}s")
    return "\n".join(replies)


def saved_turn(session, prompt: str, expect: str, timeout: float = 60) -> dict:
    """The app's saved session events for the turn that answered ``prompt``, once it finished with
    ``expect`` in its text."""

    def turn_in(records):
        turn = None
        for record in records:
            kind, data = record.get("type"), record.get("data") or {}
            if kind == "user.message":
                if turn is not None:
                    break
                if (data.get("content") or "").strip() == prompt:
                    turn = {"models": [], "text": "", "api_calls": [], "errors": [], "done": False}
            elif turn is None:
                continue
            elif kind == "assistant.message":
                turn["text"] += data.get("content") or ""
                if data.get("model"):
                    turn["models"].append(data["model"])
                if data.get("apiCallId"):
                    turn["api_calls"].append(str(data["apiCallId"])[:9])
            elif kind in ("session.error", "model.call_failure"):
                turn["errors"].append({"type": kind, "data": data})
            elif kind in ("assistant.turn_end", "session.idle"):
                turn["done"] = True
        return turn

    def finished():
        for records in agent_sessions(session, "copilot").values():
            turn = turn_in(records)
            if turn and turn["done"] and expect in turn["text"]:
                return turn
        return None

    turn = _wait_until(finished, timeout)
    assert turn, f"The app's session events never finished the turn for {prompt!r} with {expect!r}"
    session.record(f"copilot-app-turn-{len(prompt)}-{prompt[-8:]}.json", turn)
    return turn


def assert_no_credentials_on_disk(session, secrets: dict[str, str], allowed: dict[str, Path]):
    """No file under the home holds any of ``secrets``, except each one's own ``allowed`` file."""
    for path in session.home.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        data = path.read_bytes()
        for name, value in secrets.items():
            if path != allowed.get(name):
                assert value.encode() not in data, f"{path} holds the {name}"
