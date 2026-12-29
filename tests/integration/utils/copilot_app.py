"""Drive the GitHub Copilot desktop app on macOS and Windows: the latest release, a restored GitHub
sign-in, and the OS accessibility API (AX on macOS, UI Automation on Windows)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import plistlib
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections import deque
from pathlib import Path

from .evidence import agent_sessions
from .harness import process_group_options
from .macos_app import AX_CLIENT_SOURCE, OSASCRIPT
from .windows_app import UIA_CLIENT, WindowsUIAProcess

LATEST_RELEASE_API = "https://api.github.com/repos/github/app/releases/latest"
RELEASE_DOWNLOAD = "https://github.com/github/app/releases/download"
MACOS_ASSET = "GitHub-Copilot-darwin-arm64.zip"
WINDOWS_ASSET = "GitHub-Copilot-windows-x64-setup.exe"
RELEASE_VERSION_ENV = "UG_INTEGRATION_COPILOT_APP_VERSION"
RELEASE_SHA256_ENV = "UG_INTEGRATION_COPILOT_APP_SHA256"
REPLACE_ENV = "UG_INTEGRATION_COPILOT_APP_REPLACE"
INSTALLER_ENV = {
    "darwin": ("HOME", "PATH", "TMPDIR", "LANG"),
    "win32": (
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATH",
        "PATHEXT",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
    ),
}
ERROR_NOT_FOUND = 1168
UPDATE_TIMEOUT_S = 300
MACOS_BUNDLE = Path("/Applications/GitHub Copilot.app")
KEYRING_SERVICE = "github-copilot-app"
LOGIN_FIELDS = ("token", "account_id", "login", "host", "client_id", "scope")
LOGIN_ENV = "UG_INTEGRATION_COPILOT_APP_LOGIN"
APP_LABEL_SUFFIX = " (Databricks)"
RESTART_HINT = "Restart the GitHub Copilot app"
STEP_TIMEOUT_S = 60
POLL_S = 1.0
SIGN_IN_WALL = r"^Sign in to GitHub"
USER_MENU = re.compile(r"^(.+)(, open user menu)$")
PICKER = r"model and reasoning(, [^,]+)?$"

# The roles each OS's accessibility API gives the app's web controls: WebKit's AX roles on macOS,
# and on Windows the MSAA roles UIA sees, because the app turns WebView2's UIA provider off.
ROLES = {
    "darwin": {
        "button": ("AXButton",),
        "entry": ("AXTextArea", "AXTextField"),
        "picker": ("AXPopUpButton", "AXComboBox", "AXMenuButton", "AXButton"),
        "menu item": ("AXMenuItem",),
        "model row": ("AXMenuItem", "AXMenuItemRadio", "AXRadioButton", "AXCheckBox"),
        "heading": ("AXHeading",),
    },
    "win32": {
        "button": ("ControlType.Button",),
        "entry": ("ControlType.Edit", "ControlType.Document"),
        "picker": ("ControlType.ComboBox", "ControlType.Button", "ControlType.SplitButton"),
        "menu item": ("ControlType.MenuItem",),
        "model row": (
            "ControlType.MenuItem",
            "ControlType.RadioButton",
            "ControlType.ListItem",
            "ControlType.CheckBox",
        ),
        "heading": ("ControlType.Text", "ControlType.Header", "ControlType.Group"),
    },
}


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
            f"{LOGIN_ENV} must be a JSON object with the string fields " + ", ".join(LOGIN_FIELDS)
        )
    return {field: login[field].strip() for field in LOGIN_FIELDS}


def required_login() -> dict[str, str]:
    raw = os.environ.get(LOGIN_ENV, "").strip()
    if not raw:
        raise AssertionError(
            "Signing the GitHub Copilot app in needs the COPILOT_APP_LOGIN secret (passed as "
            f"{LOGIN_ENV}): JSON with token, account_id, login, host, client_id and scope. "
            "The steps before sign-in ran: install, launch and the signed-out wall."
        )
    return parse_login(raw)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version)[:3])


def _asset() -> str:
    if sys.platform == "darwin":
        return MACOS_ASSET
    if sys.platform == "win32":
        return WINDOWS_ASSET
    raise AssertionError("The GitHub Copilot app journey runs on macOS and Windows")


def latest_release() -> dict[str, str]:
    """The latest app release's version and this OS's asset with its SHA-256: the one CI resolved
    for the job, or else GitHub's latest release, which must publish the asset's digest."""
    asset = _asset()
    version = os.environ.get(RELEASE_VERSION_ENV, "").strip()
    sha256 = os.environ.get(RELEASE_SHA256_ENV, "").strip()
    if not (version or sha256):
        request = urllib.request.Request(
            LATEST_RELEASE_API, headers={"Accept": "application/vnd.github+json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                release = json.loads(response.read())
        except OSError as error:
            raise AssertionError(
                f"Resolving the latest app release failed ({error}); set {RELEASE_VERSION_ENV} "
                f"and {RELEASE_SHA256_ENV}"
            ) from error
        version = str(release.get("tag_name") or "").removeprefix("v")
        digest = next(
            (
                str(item.get("digest") or "")
                for item in release.get("assets") or []
                if item.get("name") == asset
            ),
            "",
        )
        sha256 = digest.removeprefix("sha256:") if digest.startswith("sha256:") else ""
    assert re.fullmatch(r"\d+\.\d+\.\d+", version), f"No release version: {version!r}"
    assert re.fullmatch(r"[0-9a-f]{64}", sha256), f"No SHA-256 for {asset} in v{version}"
    return {"version": version, "asset": asset, "sha256": sha256}


def _download(cache: Path, release: dict[str, str]) -> tuple[Path, bool]:
    cache.mkdir(parents=True, exist_ok=True)
    asset, sha256 = release["asset"], release["sha256"]
    path = cache / f"{sha256}-{asset}"
    downloaded = not path.is_file()
    checked = cache / f"{sha256}.part" if downloaded else path
    if downloaded:
        url = f"{RELEASE_DOWNLOAD}/v{release['version']}/{asset}"
        with urllib.request.urlopen(url, timeout=60) as response:
            with checked.open("wb") as out:
                shutil.copyfileobj(response, out, 1 << 20)
    digest = _sha256(checked)
    assert digest == sha256, f"{checked} has sha256 {digest}, not the release's {sha256}"
    if downloaded:
        checked.replace(path)
    return path, downloaded


def _windows_app() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/GitHub Copilot/github.exe"


def app_executable() -> Path:
    if sys.platform == "darwin":
        return MACOS_BUNDLE / "Contents/MacOS/github"
    return _windows_app()


def installed_version() -> str | None:
    if sys.platform == "darwin":
        try:
            info = plistlib.loads((MACOS_BUNDLE / "Contents/Info.plist").read_bytes())
        except OSError:
            return None
        return info.get("CFBundleShortVersionString")
    if not _windows_app().is_file():
        return None
    return _windows_file_version(_windows_app())


def _windows_file_version(path: Path) -> str | None:
    """The executable's fixed file version, as major.minor.patch."""
    import ctypes
    from ctypes import wintypes

    version = ctypes.WinDLL("version")
    size = version.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return None
    data = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(str(path), 0, size, data):
        return None
    pointer, length = ctypes.c_void_p(), wintypes.UINT()
    if not version.VerQueryValueW(data, "\\", ctypes.byref(pointer), ctypes.byref(length)):
        return None
    fixed = ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD * 13)).contents
    most, least = fixed[2], fixed[3]
    return f"{most >> 16}.{most & 0xFFFF}.{least >> 16}"


def installer_environment() -> dict[str, str]:
    """The installer's environment: never the suite's credentials or the app's GitHub login."""
    return {name: os.environ[name] for name in INSTALLER_ENV[sys.platform] if name in os.environ}


def install_latest_app(cache: Path) -> dict:
    """Install the latest app release, downloaded once into ``cache`` under its digest."""
    if os.environ.get(REPLACE_ENV) != "1":
        raise AssertionError(
            "The GitHub Copilot app journey replaces the installed app and quits a running one; "
            f"set {REPLACE_ENV}=1 to run it on this machine"
        )
    release = latest_release()
    before = installed_version()
    package, downloaded = _download(cache, release)
    if before != release["version"]:
        if sys.platform == "darwin":
            shutil.rmtree(MACOS_BUNDLE, ignore_errors=True)
            subprocess.run(
                ["/usr/bin/ditto", "-x", "-k", str(package), "/Applications"],
                env=installer_environment(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=True,
                timeout=900,
            )
        else:
            # The per-user NSIS installer, the build the app's own updater serves on Windows.
            result = subprocess.run(
                [str(package), "/S"],
                env=installer_environment(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=900,
            )
            assert result.returncode == 0, f"The app installer exited {result.returncode}"
    version = installed_version()
    assert version == release["version"], f"The installed app is {version}, not {release}"
    return {
        **release,
        "downloaded": downloaded,
        "before": before,
        "executable": str(app_executable()),
    }


def _wait_until(check, timeout: float):
    deadline = time.monotonic() + timeout
    while True:
        if value := check():
            return value
        if time.monotonic() >= deadline:
            return None
        time.sleep(POLL_S)


def _windows_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        kernel.CloseHandle(handle)


def alive(pid: int) -> bool:
    # os.kill on Windows terminates the process instead of probing it.
    if sys.platform == "win32":
        return _windows_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _windows_image_pids(image: Path) -> list[int]:
    import ctypes
    from ctypes import wintypes

    psapi = ctypes.WinDLL("psapi")
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    ids = (wintypes.DWORD * 4096)()
    needed = wintypes.DWORD()
    assert psapi.EnumProcesses(ids, ctypes.sizeof(ids), ctypes.byref(needed))
    wanted = os.path.normcase(str(image))
    found = []
    for pid in ids[: needed.value // ctypes.sizeof(wintypes.DWORD)]:
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            continue
        try:
            buffer = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buffer))
            if kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                if os.path.normcase(buffer.value) == wanted:
                    found.append(int(pid))
        finally:
            kernel.CloseHandle(handle)
    return found


def _windows_keys(*keys: str, text: str = "") -> None:
    """Send real key presses to the foreground window: named keys, or ``text`` as characters."""
    import ctypes
    from ctypes import wintypes

    class KeyboardInput(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class Union(ctypes.Union):
        _fields_ = [("ki", KeyboardInput), ("padding", ctypes.c_byte * 32)]

    class Input(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", Union)]

    codes = {"Escape": 0x1B, "Return": 0x0D, "Control": 0x11, "Shift": 0x10, "A": 0x41, "E": 0x45}
    events = []
    for key in keys:
        *held, last = (codes[part] for part in key.split("+"))
        events += [(code, 0, 0) for code in held]
        events += [(last, 0, 0), (last, 0, 2)]
        events += [(code, 0, 2) for code in reversed(held)]
    for char in text:
        events += [(0, ord(char), 4), (0, ord(char), 4 | 2)]
    user = ctypes.WinDLL("user32", use_last_error=True)
    for vk, scan, flags in events:
        event = Input(type=1)
        event.ki = KeyboardInput(vk, scan, flags, 0, 0)
        assert user.SendInput(1, ctypes.byref(event), ctypes.sizeof(Input)) == 1
        time.sleep(0.01)


def _windows_credential(target: str, user: str | None = None, blob: bytes | None = None):
    """Write (``blob``), delete (no ``user``) or read the shape of a generic Windows credential."""
    import ctypes
    from ctypes import wintypes

    class Credential(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    if blob is not None:
        data = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
        credential = Credential(
            Type=1,
            TargetName=target,
            Comment="",
            CredentialBlobSize=len(blob),
            CredentialBlob=ctypes.cast(data, ctypes.POINTER(ctypes.c_ubyte)),
            # CRED_PERSIST_SESSION: gone at logoff even when teardown never runs.
            Persist=1,
            TargetAlias="",
            UserName=user,
        )
        if not advapi.CredWriteW(ctypes.byref(credential), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        return None
    if user is None:
        if not advapi.CredDeleteW(target, 1, 0):
            error = ctypes.get_last_error()
            if error != ERROR_NOT_FOUND:
                raise OSError(f"Deleting the app's Windows credential failed with error {error}")
        return None
    pointer = ctypes.POINTER(Credential)()
    if not advapi.CredReadW(target, 1, 0, ctypes.byref(pointer)):
        return None
    try:
        found = pointer.contents
        return {"user": found.UserName, "persist": found.Persist, "size": found.CredentialBlobSize}
    finally:
        advapi.CredFree(pointer)


class AppDesktop:
    """The installed app, launched in the session environment, and the accessibility client that
    drives it. Screenshots stop once a sign-in is restored, so none shows the account."""

    def __init__(self, session, version: str):
        self.session = session
        self.versions = [version]
        self.running = False
        self.home = session.home
        self.platform = sys.platform
        self.roles = ROLES.get(self.platform, {})
        self.executable = app_executable()
        self.log_path = session.home.parent / "copilot-app.log"
        self.launched: list[subprocess.Popen] = []
        self.actions: list[str] = []
        self.signed_in = False
        self.shots = 0
        self.keychain: Path | None = None
        self.private: set[str] = set()
        self.raw_labels: dict[str, str] = {}
        self.credential: str | None = None
        self._uia: tuple[int, WindowsUIAProcess] | None = None
        self.client = session.home.parent / "macos-ax"
        self.started = time.monotonic()
        self.lifecycle = deque(maxlen=128)

    def __enter__(self):
        if self.platform == "win32":
            # The Windows app resolves its home from the user profile, not USERPROFILE, and
            # honors COPILOT_HOME, as ug does.
            self.session.env["COPILOT_HOME"] = str(self.home / ".copilot")
        if self.platform == "darwin":
            self.session.run(
                "swiftc",
                "-O",
                "-o",
                str(self.client),
                str(AX_CLIENT_SOURCE),
                binary=Path("/usr/bin/xcrun"),
                timeout=600,
            )
            self._create_keychain()
        self.log = self.log_path.open("a", encoding="utf-8")
        return self

    def __exit__(self, kind, value, traceback):
        try:
            if kind is not None:
                self.screenshot("failure")
            self.session.record("copilot-app-actions.json", self.actions)
            self.session.record("copilot-app-versions.json", self.versions)
        finally:
            self._record_lifecycle(kind)
            self._stop()

    def _observe(self, event: str, **fields) -> None:
        if self.platform == "darwin":
            with contextlib.suppress(Exception):
                self.lifecycle.append(
                    {
                        "event": event,
                        "unix_seconds": time.time(),
                        "elapsed_seconds": time.monotonic() - self.started,
                        **fields,
                    }
                )

    def _record_lifecycle(self, error_type) -> None:
        if self.platform != "darwin":
            return
        # Diagnostics must not replace the original test failure or capture app labels.
        with contextlib.suppress(Exception):
            self._observe("exit", error_type=error_type.__name__ if error_type else None)
            ci = {
                key: os.environ.get(key, "")[:160] or None
                for key in (
                    "GITHUB_RUN_ID",
                    "GITHUB_RUN_ATTEMPT",
                    "GITHUB_REPOSITORY",
                    "GITHUB_JOB",
                    "GITHUB_SHA",
                )
            }
            ci["run_url"] = (
                f"https://github.com/{ci['GITHUB_REPOSITORY']}/actions/runs/"
                f"{ci['GITHUB_RUN_ID']}/attempts/{ci['GITHUB_RUN_ATTEMPT']}"
                if all(
                    ci[key] for key in ("GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")
                )
                else None
            )
            self.session.record(
                "copilot-app-lifecycle.json",
                {
                    "schema_version": 1,
                    "test_id": self.session.artifacts.name[:160],
                    "app_version": self.versions[-1],
                    "macos_version": platform.mac_ver()[0] or None,
                    "python_version": platform.python_version(),
                    "ci": ci,
                    "processes": [
                        {"pid": proc.pid, "returncode": proc.poll()} for proc in self.launched[-16:]
                    ],
                    "events": list(self.lifecycle),
                },
            )

    def _observe_mac_tree(self, started, pid, result, error_type) -> None:
        with contextlib.suppress(Exception):
            keys = (
                "ax_trusted",
                "running_application",
                "active",
                "hidden",
                "finished_launching",
                "windowserver_windows",
                "windowserver_onscreen_windows",
            )
            metadata = dict.fromkeys(keys)
            stderr = result.stderr if result is not None else ""
            for line in stderr.splitlines():
                if line.startswith("AX diagnostics: ") and len(line) < 2048:
                    try:
                        raw = json.loads(line.removeprefix("AX diagnostics: "))
                        for key in keys:
                            value = raw.get(key)
                            if value is None or type(value) in (bool, int):
                                metadata[key] = value
                    except (ValueError, AttributeError):
                        metadata["metadata_invalid"] = True
            self._observe(
                "tree",
                pid=pid,
                duration_seconds=time.monotonic() - started,
                helper_returncode=result.returncode if result is not None else None,
                error_type=error_type,
                ax_error_count=sum(line.startswith("AX error: ") for line in stderr.splitlines()),
                **metadata,
            )

    def redact(self, text: str) -> str:
        """``text`` without the suite's secrets or the signed-in account's names."""
        text = self.session.redact(text)
        for value in sorted(self.private, key=len, reverse=True):
            text = text.replace(value, "<redacted>")
        return text

    def _stop(self) -> None:
        with contextlib.suppress(Exception):
            self.quit()
        self._close_uia()
        credential_error = None
        if self.credential:
            try:
                _windows_credential(self.credential)
            except OSError as error:
                credential_error = error
        if self.keychain:
            with contextlib.suppress(Exception):
                self._security("delete-keychain", str(self.keychain))
            with contextlib.suppress(Exception):
                self._restore_keychains()
        if log := getattr(self, "log", None):
            log.close()
            text = self.redact(self.log_path.read_text(errors="replace"))
            self.session.record("copilot-app-log.json", {"log": text[-20000:]})
        if credential_error:
            raise credential_error

    # The macOS keychain

    def _security(self, *args: str, input_text: str | None = None, ok: bool = True):
        return self.session.run(
            *args, binary=Path("/usr/bin/security"), input_text=input_text, ok=ok, timeout=60
        )

    def _security_unrecorded(self, commands: str) -> None:
        """Run ``security -i`` commands from stdin, so the secrets in them stay off every argv and
        out of the recorded commands."""
        done = subprocess.run(
            ["/usr/bin/security", "-i"],
            input=commands,
            env=self.session.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert done.returncode == 0, self.redact(done.stderr[-2000:])

    def _create_keychain(self) -> None:
        """A scratch keychain, unlocked and never locking, as the user domain's default.

        The app keeps its GitHub token and provider secrets in the default keychain; a locked or
        missing one shows a dialog that would hang the job."""
        # Security resolves the user's keychains from HOME; a fresh home has none.
        keychains = self.session.home / "Library/Keychains"
        keychains.mkdir(parents=True, exist_ok=True)
        (self.session.home / "Library/Preferences").mkdir(parents=True, exist_ok=True)
        self.keychain = keychains / "copilot-app.keychain-db"
        self.keychain_password = secrets.token_hex(16)
        # A fresh home has neither setting, and `security` reports that as an error.
        self.previous_keychains = {
            setting: re.findall(
                r'"([^"]+)"', self._security(setting, "-d", "user", ok=False).stdout
            )
            for setting in ("default-keychain", "list-keychains")
        }
        self._security_unrecorded(f"create-keychain -p {self.keychain_password} {self.keychain}\n")
        self._security("set-keychain-settings", str(self.keychain))
        self._security_unrecorded(f"unlock-keychain -p {self.keychain_password} {self.keychain}\n")
        self._security("list-keychains", "-d", "user", "-s", str(self.keychain))
        self._security("default-keychain", "-d", "user", "-s", str(self.keychain))
        default = self._security("default-keychain", "-d", "user").stdout
        assert str(self.keychain) in default, default

    def _restore_keychains(self) -> None:
        if searched := self.previous_keychains["list-keychains"]:
            self._security("list-keychains", "-d", "user", "-s", *searched)
        if default := self.previous_keychains["default-keychain"]:
            self._security("default-keychain", "-d", "user", "-s", default[0])

    def _team_id(self) -> str:
        signed = self.session.run(
            "-dv", "--verbose=2", str(MACOS_BUNDLE), binary=Path("/usr/bin/codesign"), timeout=60
        )
        team = re.search(r"(?m)^TeamIdentifier=(\w+)$", signed.stderr)
        assert team, "The app bundle has no TeamIdentifier"
        return team.group(1)

    def store_token(self, account: str, token: str) -> None:
        """Store the GitHub token where the app's keyring store reads it for ``account``."""
        if self.platform == "win32":
            target = f"{account}.{KEYRING_SERVICE}"
            _windows_credential(target, account, token.encode("utf-16-le"))
            self.credential = target
            return
        # The partition list lets the app's team read the item without a prompt.
        team = self._team_id()
        self._security_unrecorded(
            f"add-generic-password -s {KEYRING_SERVICE} -a {account} -A -w {token} "
            f"{self.keychain}\n"
            f"set-generic-password-partition-list -S apple-tool:,apple:,teamid:{team} "
            f"-s {KEYRING_SERVICE} -a {account} -k {self.keychain_password} {self.keychain}\n"
        )
        assert self.stored_token(account) == {"found": True}, "The keychain item was not stored"

    def stored_token(self, account: str) -> dict | None:
        """The stored credential's shape, without its secret."""
        if self.platform == "win32":
            return _windows_credential(f"{account}.{KEYRING_SERVICE}", account)
        found = self._security(
            "find-generic-password",
            "-s",
            KEYRING_SERVICE,
            "-a",
            account,
            str(self.keychain),
            ok=False,
        )
        return {"found": found.returncode == 0}

    # The app

    def current_version(self) -> str:
        """The installed app's version, which its own updater may have moved past the installed
        release; every version seen is recorded."""
        version = installed_version()
        assert version and version_key(version) >= version_key(self.versions[0]), (
            f"The installed app is {version}, older than the release {self.versions[0]}"
        )
        if version != self.versions[-1]:
            self.actions.append(f"the app updated itself ({self.versions[-1]} -> {version})")
            self.versions.append(version)
        return version

    def launch(self) -> int:
        version = self.current_version()
        self.actions.append(f"launch the app ({version})")
        self.running = True
        # The app never gets the suite's Databricks credential; ug's plugin uses the profile.
        env = {
            name: value
            for name, value in self.session.env.items()
            if name not in ("DATABRICKS_BEARER", "DATABRICKS_TOKEN", "DATABRICKS_CLIENT_SECRET")
        }
        proc = subprocess.Popen(
            [str(self.executable)],
            cwd=self.home,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=self.log,
            stderr=subprocess.STDOUT,
            **process_group_options(),
        )
        self.launched.append(proc)
        self._observe("launch", pid=proc.pid, app_version=version)
        return proc.pid

    def app_pids(self) -> list[int]:
        if self.platform == "win32":
            return _windows_image_pids(self.executable)
        listed = subprocess.run(
            ["/bin/ps", "-axo", "pid=,comm="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
        return [
            int(pid)
            for pid, _, command in (line.strip().partition(" ") for line in listed.splitlines())
            if command.strip() == str(self.executable)
        ]

    def alive(self, pid: int) -> bool:
        """Whether ``pid`` runs, reaping it first if this driver launched it."""
        for proc in self.launched:
            if proc.pid == pid and proc.poll() is not None:
                return False
        return alive(pid)

    def owner_pid(self) -> int | None:
        """The pid the running app wrote, if that process is alive."""
        try:
            pid = int((self.home / ".copilot/run/app-owner.pid").read_text().split()[0])
        except (OSError, ValueError, IndexError):
            return None
        return pid if self.alive(pid) else None

    def ui_pid(self) -> int:
        """The app process that owns the window."""
        for pid in (self.owner_pid(), *(proc.pid for proc in reversed(self.launched))):
            if pid and self.alive(pid):
                return pid
        pids = self.app_pids() or (self._after_update() if self.running else [])
        assert pids, "The app is not running"
        return pids[0]

    def _after_update(self) -> list[int]:
        """The app's pids after it quit to install an update its updater found: once the install
        has settled, the app relaunched by its updater, or else launched again. Nothing when the
        app quit for another reason."""

        def changed():
            version = installed_version()
            return version is None or version != self.versions[-1]

        if not _wait_until(lambda: self.app_pids() or changed(), 30):
            return []
        if pids := self.app_pids():
            self.current_version()
            return pids
        seen: list[str | None] = []

        def installed():
            seen.append(installed_version())
            return self.app_pids() or (
                len(seen) >= 5 and seen[-1] is not None and len(set(seen[-5:])) == 1
            )

        settled = _wait_until(installed, UPDATE_TIMEOUT_S)
        if isinstance(settled, list):
            self.current_version()
            return settled
        if not settled:
            raise AssertionError(f"The app's update did not settle within {UPDATE_TIMEOUT_S}s")
        self.launch()
        return _wait_until(self.app_pids, 30) or []

    def quit(self) -> None:
        """Quit every app process and wait until none is left."""
        self.running = False
        pids = self.app_pids()
        if not pids:
            return
        self.actions.append(f"quit the app ({pids})")
        self._observe("quit", pids=pids[:32])
        self._close_uia()
        for pid in pids:
            if self.platform == "win32":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=30,
                )
            else:
                with contextlib.suppress(OSError):
                    os.kill(pid, 15)
        for proc in self.launched:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=0)
        gone = _wait_until(lambda: not self.app_pids() and not any(map(self.alive, pids)), 30)
        assert gone, f"The app did not exit within 30s: {self.app_pids()}"

    # Accessibility

    def _close_uia(self) -> None:
        if self._uia:
            with contextlib.suppress(Exception):
                self._uia[1].close()
            self._uia = None

    def _uia_request(self, command: str, *args: str) -> str:
        pid = self.ui_pid()
        if not self._uia or self._uia[0] != pid or self._uia[1].broken:
            self._close_uia()
            powershell = shutil.which("powershell.exe") or "powershell.exe"
            argv = [powershell, "-NoProfile", "-NonInteractive", "-STA", "-File"]
            self._uia = (pid, WindowsUIAProcess([*argv, str(UIA_CLIENT), "session", str(pid)]))
        return self._uia[1].request(command, *args)

    def tree(self) -> list[list[str]]:
        """Each element's role and labels: title, description and value on macOS, name and value
        on Windows."""
        if self.platform == "win32":
            try:
                output = self._uia_request("tree")
            except AssertionError as error:
                if "has no window" in str(error):
                    return []
                raise
        else:
            started = time.monotonic()
            pid = result = error_type = None
            try:
                pid = self.ui_pid()
                result = subprocess.run(
                    [str(self.client), "tree", str(pid)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                output = result.stdout
            except Exception as error:
                error_type = type(error).__name__
                raise
            finally:
                self._observe_mac_tree(started, pid, result, error_type)
        rows = [line.split("\t") for line in output.splitlines() if line]
        # The user menu is named after the account's display name, which evidence must not show.
        for row in rows:
            for label in row[1:]:
                if (match := USER_MENU.match(label)) and match.group(1) != "<redacted>":
                    self.private.add(match.group(1))
        redacted = []
        for row in rows:
            labels = [self.redact(label) for label in row[1:]]
            self.raw_labels.update(zip(labels, row[1:], strict=True))
            redacted.append([row[0], *labels])
        return redacted

    def find(self, kind: str, name: str, tree: list[list[str]] | None = None) -> list[dict]:
        roles = self.roles[kind]
        pattern = re.compile(name)
        found = []
        for row in self.tree() if tree is None else tree:
            if row[0] not in roles:
                continue
            label = next((label for label in row[1:] if label and pattern.search(label)), None)
            if label is not None:
                found.append({"role": row[0], "name": label, "labels": row[1:]})
        return found

    def poll(self, kind: str, name: str, timeout: float) -> list[dict]:
        return _wait_until(lambda: self.find(kind, name), timeout) or []

    def fail(self, message: str):
        """Record the accessibility tree (and a screenshot while signed out), then fail."""
        # Element names can carry the signed-in account, and the failure text reaches the job log.
        message = self.redact(message)
        try:
            tree = self.tree()
        except Exception as error:  # noqa: BLE001 (the tree is evidence for the real failure)
            tree = repr(error)
        self.session.record(
            f"copilot-app-tree-{len(self.actions)}.json", {"failure": message, "tree": tree}
        )
        self.screenshot(f"failure-{len(self.actions)}")
        raise AssertionError(message)

    def wait(self, kind: str, name: str, timeout: float = STEP_TIMEOUT_S) -> list[dict]:
        found = self.poll(kind, name, timeout)
        if not found:
            self.fail(f"The app never showed a {kind} matching {name!r} within {timeout}s")
        return found

    def press(self, kind: str, name: str, timeout: float = STEP_TIMEOUT_S) -> dict:
        """Click the first matching element: a mouse click on its frame on macOS (AXPress for a
        model row), UIA Invoke (or focus, for a text box) on Windows."""
        target = self.wait(kind, name, timeout)[0]
        label = self.raw_labels.get(target["name"], target["name"])
        where = ""
        try:
            if self.platform == "win32":
                self._uia_request("click", target["role"], label, "10")
            else:
                pid = str(self.ui_pid())
                # A posted click doesn't select a row of the nested Model menu; AXPress does.
                if kind == "model row":
                    argv = ["press", pid, target["role"], label]
                else:
                    argv = ["click", pid, target["role"], label, "10"]
                # Not session.run: a failed click prints the whole tree, account names included.
                clicked = subprocess.run(
                    [str(self.client), *argv],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                assert clicked.returncode == 0, clicked.stderr[-4000:]
                if argv[0] == "click":
                    where = f" at {clicked.stderr.strip().rpartition(' at ')[2]}"
        except AssertionError as error:
            self.fail(f"Clicking the {kind} {target['name']!r} failed: {error}")
        self.actions.append(f"press {kind} {target['name']!r}{where}")
        return target

    def _osascript(self, body: str, *args: str) -> None:
        script = (
            "on run argv\n"
            'tell application "System Events"\n'
            "set frontmost of (first process whose unix id is (item 1 of argv as integer)) to true\n"
            f"{body}"
            "end tell\n"
            "end run"
        )
        self.session.run("-e", script, str(self.ui_pid()), *args, binary=OSASCRIPT, timeout=60)

    def type_text(self, text: str) -> None:
        self.actions.append(f"type {text!r}")
        if self.platform == "win32":
            _windows_keys(text=text)
        else:
            self._osascript("keystroke (item 2 of argv)\n", text)

    def key(self, *keys: str) -> None:
        self.actions.append(f"key {' '.join(keys)}")
        if self.platform == "win32":
            _windows_keys(*keys)
        else:
            codes = {"Escape": 53, "Return": 36}
            self._osascript("".join(f"key code {codes[key]}\n" for key in keys))

    def open_picker(self) -> None:
        """Open the composer's model picker with its own shortcut from the composer: a posted
        mouse click on macOS and UIA Invoke on Windows only show its tooltip, and the shortcut does
        nothing while another control, such as the New button, has focus."""
        self.wait("picker", PICKER)
        self.press("entry", r"^Message$")
        if self.platform == "win32":
            self.key("Control+Shift+E")
            return
        self.actions.append("key Command+Shift+E")
        self._osascript('keystroke "e" using {command down, shift down}\n')

    def screenshot(self, name: str) -> None:
        if self.signed_in or not self.app_pids():
            return
        self.shots += 1
        path = self.session.artifacts / f"copilot-app-{self.shots:02d}-{name}.png"
        with contextlib.suppress(Exception):
            if self.platform == "win32":
                self._uia_request("screenshot", str(path))
            else:
                subprocess.run(
                    ["/usr/sbin/screencapture", "-x", str(path)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=30,
                )


def _has_accounts_table(database: Path) -> bool:
    if not database.is_file():
        return False
    try:
        with contextlib.closing(sqlite3.connect(database, timeout=5)) as connection:
            return bool(
                connection.execute(
                    "select 1 from sqlite_master where type = 'table' and name = 'accounts'"
                ).fetchone()
            )
    except sqlite3.Error:
        return False


def open_signed_out(desktop: AppDesktop) -> None:
    """Launch the app signed out, wait for its sign-in wall and its migrated database, and quit it
    again."""
    desktop.launch()
    desktop.wait("button", SIGN_IN_WALL, 120)
    desktop.session.record("copilot-app-signed-out-tree.json", desktop.tree())
    desktop.screenshot("signed-out")
    database = desktop.home / ".copilot/data.db"
    if not _wait_until(lambda: _has_accounts_table(database), 120):
        desktop.fail("The signed-out app never created its accounts table in ~/.copilot/data.db")
    desktop.quit()


def _account_name(login: dict[str, str]) -> str | None:
    """The account's display name, which the app shows and evidence must not."""
    request = urllib.request.Request(
        f"https://api.{login['host']}/user",
        headers={"Authorization": f"Bearer {login['token']}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            name = json.loads(response.read()).get("name")
    except (OSError, ValueError):
        return None
    return name.strip() if isinstance(name, str) and name.strip() else None


def restore_login(desktop: AppDesktop, login: dict[str, str]) -> None:
    """Sign the app in with a captured login: its stored token and its account row.

    The app creates and migrates its own database on a first, signed-out launch; the restore then
    adds only what a device-flow sign-in stores for the account. Onboarding is not seeded."""
    database = desktop.home / ".copilot/data.db"
    assert database.is_file(), "The signed-out app created no data.db"
    account = login["account_id"]
    desktop.signed_in = True
    if name := _account_name(login):
        desktop.private.add(name)
    desktop.store_token(account, login["token"])
    settings = {"tokenType": "bearer", "scope": login["scope"], "clientId": login["client_id"]}
    with contextlib.closing(sqlite3.connect(database, timeout=30)) as connection, connection:
        connection.execute(
            "insert into accounts (id, login, host, kind, is_default, settings_json) "
            "values (?, ?, ?, 'github', 1, ?)",
            (account, login["login"], login["host"], json.dumps(settings)),
        )
    desktop.actions.append("restored the captured sign-in")


def finish_onboarding(desktop: AppDesktop) -> None:
    """Continue as the signed-in account, skip connecting a folder, and wait for the composer."""
    desktop.press("button", r"^Continue as @", 120)
    desktop.press("button", r"^Skip$")
    desktop.wait("entry", r"^Message$")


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


def _extension_events(log: Path) -> list[dict]:
    events = []
    for path in (log.with_name(log.name + ".1"), log):
        if path.is_file():
            for line in path.read_text(errors="replace").splitlines():
                with contextlib.suppress(ValueError):
                    events.append(json.loads(line))
    return [event for event in events if isinstance(event, dict)]


def _record_restart(desktop: AppDesktop, **found) -> None:
    folder = plugin_dir(desktop.session)
    restart_log = folder / "app-restart.log"
    debug = folder / "seat-relay-debug.log"
    extension = debug.read_text(errors="replace")[-20000:] if debug.is_file() else None
    desktop.session.record(
        "copilot-app-restart.json",
        {
            **found,
            "log": restart_log.read_text() if restart_log.is_file() else None,
            "files": sorted(path.name for path in folder.iterdir()),
            "extension_log": desktop.redact(extension) if extension else None,
        },
    )


def wait_for_restart(desktop: AppDesktop, reopened: int, timeout: float = 240) -> int:
    """Wait for ug's plugin to restart the app once, and return the relaunched app's pid."""
    log = plugin_dir(desktop.session) / "app-restart.log"

    def relaunched():
        pid = desktop.owner_pid()
        text = log.read_text() if log.is_file() else ""
        return pid if pid and pid != reopened and "relaunched" in text else None

    pid = _wait_until(relaunched, timeout)
    _record_restart(desktop, pid=pid)
    if not pid:
        desktop.fail(f"ug's plugin did not restart the app within {timeout}s")
    desktop.actions.append(f"ug restarted the app ({reopened} -> {pid})")
    return pid


def wait_for_restart_hint(desktop: AppDesktop, timeout: float = 240) -> None:
    """Wait for ug's plugin to sync its rows into the reopened app and post its restart hint
    instead of restarting it, as it does on Windows."""
    debug = plugin_dir(desktop.session) / "seat-relay-debug.log"

    def restart_result():
        results = [
            event.get("result")
            for event in _extension_events(debug)
            if event.get("event") == "restart"
        ]
        return results[-1] if results else None

    result = _wait_until(restart_result, timeout)

    def hint():
        return [
            record["data"]["message"]
            for records in agent_sessions(desktop.session, "copilot").values()
            for record in records
            if record.get("type") == "session.info"
            and RESTART_HINT in str((record.get("data") or {}).get("message"))
        ]

    shown = _wait_until(hint, 30) if result == "unsupported" else None
    _record_restart(desktop, restart=result, hint=shown, pid=desktop.owner_pid())
    if result != "unsupported" or not shown:
        desktop.fail(f"ug's plugin did not post its restart hint within {timeout}s: {result!r}")
    desktop.actions.append("ug's plugin posted its restart hint")


def row_label(row: dict) -> str:
    """A picker row's model label, without the provider details the app appends after commas
    (", Databricks Claude, Other providers")."""
    head, suffix, _ = row["name"].partition(APP_LABEL_SUFFIX + ", ")
    return head + APP_LABEL_SUFFIX if suffix else row["name"]


def open_model_rows(
    desktop: AppDesktop,
    rows: str = r"\(Databricks\)(, .+)?$",
    *,
    empty: bool = False,
    search: str = "",
) -> list[dict]:
    """Open the composer's Model submenu and return its rows once one matches ``rows``, or no
    rows when ``empty`` and the submenu says it has no models (or a search for ``search`` matches
    none). On Windows ``search`` goes into the submenu's model search first: UIA sees only the rows
    its scrolled list has rendered.

    A press right after a pick can land while the last menu is still closing, so the menu is
    opened again then."""

    searched = bool(search) and desktop.platform == "win32"

    def listed():
        # Rows from the read that showed the submenu ready: a later read of a submenu that has
        # closed since lists none, which would pass for no Databricks row.
        tree = desktop.tree()
        ready = desktop.find("model row", rows, tree)
        if not ready and empty:
            # A settled search that matches nothing has answered too.
            if searched:
                ready = desktop.find("entry", r"^Search models$", tree)
            else:
                ready = desktop.find("menu item", r"^No models available$", tree)
        return [desktop.find("model row", r".", tree)] if ready else None

    for attempt in range(4):
        desktop.open_picker()
        if not desktop.poll("menu item", r"^Model, ", 3):
            if not attempt:
                desktop.session.record(
                    f"copilot-app-picker-{len(desktop.actions)}.json", desktop.tree()
                )
            continue
        desktop.press("menu item", r"^Model, ")
        if searched:
            _search_models(desktop, search)
            if not attempt:
                desktop.session.record(
                    f"copilot-app-model-search-{len(desktop.actions)}.json", desktop.tree()
                )
        if snapshot := _wait_until(listed, 5):
            return snapshot[0]
        # A shortcut or typing into a menu left open can pick a row.
        desktop.key("Escape", "Escape")
    desktop.fail("The model picker never listed its Model submenu")
    raise AssertionError  # unreachable


def search_term(model: str) -> str:
    """The word of ``model`` the Model submenu's search gets: its last word with a letter. A space
    typed while focus has slipped from the search box onto the list picks the focused row."""
    return [word for word in model.split() if re.search(r"[A-Za-z]", word)][-1]


def _search_models(desktop: AppDesktop, text: str) -> None:
    """Type ``text`` into the Model submenu's search and wait until its rows stop changing."""
    for attempt in range(2):
        desktop.press("entry", r"^Search models$")
        if attempt:
            desktop.key("Control+A")
        desktop.type_text(text)
        if _wait_until(lambda: desktop.find("entry", f"^{re.escape(text)}$"), 5):
            break
    else:
        desktop.fail(f"The model search never showed {text!r}")
    seen: list[list[str]] = []

    def settled():
        seen.append(sorted(row["name"] for row in desktop.find("model row", r".")))
        return len(seen) >= 3 and seen[-1] == seen[-2] == seen[-3]

    if not _wait_until(settled, 15):
        desktop.fail(f"The Model submenu kept changing after the search for {text!r}")


def _record_turn_failure(desktop: AppDesktop) -> None:
    debug = plugin_dir(desktop.session) / "seat-relay-debug.log"
    extension = debug.read_text(errors="replace")[-20000:] if debug.is_file() else ""
    errors = [
        record
        for records in agent_sessions(desktop.session, "copilot").values()
        for record in records
        if record.get("type") in ("session.error", "session.warning", "model.call_failure")
    ]
    desktop.session.record(
        f"copilot-app-turn-failure-{len(desktop.actions)}.json",
        {
            "extension_log": desktop.redact(extension),
            "errors": json.loads(desktop.redact(json.dumps(errors))),
        },
    )


def _chip_shows(desktop: AppDesktop, model: str) -> bool:
    return any(model in chip["name"] for chip in desktop.find("picker", PICKER))


def pick_model(desktop: AppDesktop, label: str) -> None:
    """Pick the picker row named ``label`` in a new chat and wait for the composer to show it."""
    desktop.press("button", r"^New$")
    desktop.wait("entry", r"^Message$")
    model = label.removesuffix(APP_LABEL_SUFFIX)
    # A new chat starts on the last model used, and picking that row again returns it to Default.
    if _chip_shows(desktop, model):
        return
    rows = open_model_rows(desktop, f"^{re.escape(label)}(, .+)?$", search=search_term(model))
    desktop.session.record(f"copilot-app-rows-{len(desktop.actions)}.json", rows)
    if not any(row_label(row) == label for row in rows):
        desktop.fail(f"The picker has no row {label!r}")
    desktop.press("model row", f"^{re.escape(label)}(, .+)?$")
    if not _wait_until(lambda: _chip_shows(desktop, model), 10):
        desktop.fail(f"The composer never showed {model!r} as its model")
    # AXPress picks the row but leaves the menu open, and typing then goes to its model search.
    desktop.key("Escape", "Escape")

    def closed():
        return _wait_until(lambda: not desktop.find("menu item", r"^Model, "), 5)

    if not closed():
        # On Windows the first Escape can go to the model search's text instead of the submenu.
        if desktop.platform == "win32":
            desktop.key("Escape")
        if not closed():
            desktop.fail("The model picker stayed open after the pick")
    if not _chip_shows(desktop, model):
        desktop.fail(f"Closing the picker changed the model from {model!r}")


def _composer_values(desktop: AppDesktop) -> list[str]:
    return [row["labels"][-1] for row in desktop.find("entry", r"^Message$")]


def _composer_holds(desktop: AppDesktop, prompt: str) -> bool:
    return any(value.strip() == prompt for value in _composer_values(desktop))


def send(desktop: AppDesktop, prompt: str, expect: str, timeout: float = 180) -> str:
    """Type ``prompt`` into the composer, send it with Return, and return the turn's reply headings
    once one shows ``expect``, or the headings it showed by ``timeout``.

    The model can say something before a tool call, such as renaming the chat, and answer after."""
    before = len(desktop.find("heading", r"^Copilot said: "))
    for attempt in range(2):
        desktop.press("entry", r"^Message$")
        desktop.type_text(prompt)
        if desktop.platform != "win32" or _wait_until(lambda: _composer_holds(desktop, prompt), 5):
            break
        # On Windows keys sent while the app moves focus after a pick can land nowhere; they are
        # typed again then.
        if attempt or any(_composer_values(desktop)):
            desktop.fail(f"The composer never held the prompt {prompt!r}")
    desktop.key("Return")
    replies: list[str] = []

    def answered():
        replies[:] = [row["name"] for row in desktop.find("heading", r"^Copilot said: ")[before:]]
        return any(expect in reply for reply in replies)

    _wait_until(answered, timeout)
    if not replies:
        _record_turn_failure(desktop)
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
    session.record(f"copilot-app-turn-{expect}.json", turn)
    return turn


def assert_no_credentials_on_disk(session, values: dict[str, str], allowed: dict[str, Path]):
    """No file under the home holds any of ``values``, in UTF-8 or UTF-16, except each one's own
    ``allowed`` file."""
    for path in session.home.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        for name, value in values.items():
            if path != allowed.get(name):
                for encoded in (value.encode(), value.encode("utf-16-le")):
                    assert encoded not in data, f"{path} holds the {name}"
