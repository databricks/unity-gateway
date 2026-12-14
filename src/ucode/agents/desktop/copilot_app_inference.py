"""Routes the GitHub Copilot app's own GitHub Copilot models through the seat relay on Copilot
runtimes that refuse the plugin's redirect (1.0.119 and later).

ug runs its relay (:mod:`ucode.copilot_app_relay`) as a login service and points GitHub Copilot's
managed ``copilotInferenceUrl`` at it. The setting is device-wide: every Copilot client on the
machine that reads managed settings (the app, Copilot CLI, VS Code's agent host) sends its built-in
inference there, for every local user, and the relay serves only the user who configured it.

ug only writes the setting once its relay answers, never replaces a ``copilotInferenceUrl`` it
didn't write, and stops the relay only after the setting is gone: with the setting and no relay,
the app's built-in turns fail rather than go to GitHub.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from ucode import copilot_app_relay, login_service
from ucode.config_io import is_dry_run
from ucode.constants import LOOPBACK_HOST
from ucode.managed_files import (
    ManagedFileWriteUnavailable,
    copilot_managed_settings_path,
    machine_wide_only,
    managed_settings_skipped,
    read_managed_file,
    reconcile_managed_file,
    revert_managed_file,
)
from ucode.ui import print_note, print_warning

DISPLAY = "GitHub Copilot"
# The managed-backup manifest's name for this file.
TOOL = "copilot"
URL_KEY = "copilotInferenceUrl"
AUTH_PROVIDER_KEY = "copilotInferenceAuthProvider"
_SERVICE_DESCRIPTION = "ug's GitHub Copilot app relay"


@dataclass(frozen=True)
class InferenceStatus:
    """The relay's part of the app's ``ug status`` row."""

    active: bool
    warnings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


def _parse(text: str) -> dict:
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise RuntimeError(f"it isn't valid JSON ({exc})") from None
    if not isinstance(doc, dict):
        raise RuntimeError("it isn't a JSON object")
    return doc


def _dump(doc: dict) -> str:
    return json.dumps(doc, indent=2) + "\n"


def _managed() -> tuple[Path, dict] | None:
    """The managed settings file and its contents, or None on a platform without one. Raises
    RuntimeError when the file can't be read as a JSON object."""
    path = copilot_managed_settings_path()
    if path is None:
        return None
    text = read_managed_file(path)
    if text is None:
        return path, {}
    try:
        return path, _parse(text)
    except RuntimeError as exc:
        raise RuntimeError(
            f"GitHub Copilot's managed settings at {path} can't be read: {exc}"
        ) from None


def managed_url() -> str | None:
    try:
        managed = _managed()
    except RuntimeError:
        return None
    value = managed[1].get(URL_KEY) if managed else None
    return value if isinstance(value, str) else None


def _ours(url: object, config: copilot_app_relay.RelayConfig | None) -> bool:
    """Whether ``url`` is one ug wrote for ``config``'s relay, on any port."""
    if config is None or not isinstance(url, str):
        return False
    prefix = f"http://{LOOPBACK_HOST}:"
    port, _, secret = url.removeprefix(prefix).partition("/")
    return url.startswith(prefix) and port.isdigit() and secret == config.secret


def configure(state: dict, provider: str) -> str | None:
    """Register the relay for ``provider`` with ug's login service and point the managed
    ``copilotInferenceUrl`` at it.

    Returns None once both are in place, else why not (problems only warn)."""
    if is_dry_run():
        print_note("Dry run: GitHub Copilot's managed copilotInferenceUrl isn't changed.")
        return "dry run"
    if machine_wide_only():
        return (
            "the relay runs as one user, so `ug configure --global` doesn't set it up. Run `ug "
            "configure --agents copilot` as the user who uses the app"
        )
    if managed_settings_skipped():
        return (
            "it needs GitHub Copilot's machine-wide managed settings, which this run doesn't "
            "write (`--user`, UG_SKIP_OS_SETTINGS or a published configuration)"
        )
    previous = copilot_app_relay.load_config()
    try:
        managed = _managed()
    except RuntimeError as exc:
        return str(exc)
    if managed is None:
        return "this platform has no GitHub Copilot managed settings"
    path, doc = managed
    current = doc.get(URL_KEY)
    if current is not None and not _ours(current, previous):
        return f"{path} already sets {URL_KEY} to another gateway, and ug leaves it"
    if AUTH_PROVIDER_KEY in doc:
        return (
            f"{path} sets {AUTH_PROVIDER_KEY}, which would replace the GitHub token the relay "
            "needs, and ug leaves it"
        )
    config = copilot_app_relay.new_config(
        state["workspace"], state.get("profile"), provider, previous, state
    )
    previous_port = login_service.port()
    try:
        login_service.enable(config.listener())
    except (OSError, RuntimeError, ValueError) as exc:
        return f"ug couldn't start its login service: {exc}"
    if (up := login_service.wait_until_up(copilot_app_relay.LISTENER)) not in ("ours", "stale"):
        _restore_port(previous_port, current)
        return (
            "ug's login service didn't answer"
            + (" (another program holds its port)" if up == "other" else "")
            + ", so ug didn't set copilotInferenceUrl"
        )
    url = copilot_app_relay.inference_url(config)
    if current == url:
        return None
    try:
        reconcile_managed_file(
            path,
            _dump({**doc, URL_KEY: url}),
            tool=TOOL,
            display=DISPLAY,
            owned_paths=[[URL_KEY]],
            parser=_parse,
            quiet=True,
        )
    except (ManagedFileWriteUnavailable, RuntimeError) as exc:
        _restore_port(previous_port, current)
        print_note(
            f'To finish, an administrator sets "{URL_KEY}": "{url}" in {path} '
            "(or delivers it through device management)."
        )
        return f"ug couldn't update {path}: {exc}"
    return None


def _restore_port(previous_port: int | None, current: object) -> None:
    """Move the login service back to the port the managed URL still names, after moving it to a
    new one failed to reach the URL."""
    if (
        previous_port is None
        or previous_port == login_service.port()
        or not isinstance(current, str)
        or not current.startswith(f"http://{LOOPBACK_HOST}:{previous_port}/")
    ):
        return
    try:
        login_service.move_to(previous_port)
    except (OSError, RuntimeError, ValueError):
        return
    login_service.wait_until_up(copilot_app_relay.LISTENER)


def remove() -> str:
    """Take ug's ``copilotInferenceUrl`` out of the managed settings, then stop the relay.

    Returns a summary for revert."""
    if is_dry_run():
        return "dry run"
    config = copilot_app_relay.load_config()
    try:
        revert_managed_file(TOOL, display=DISPLAY, parser=_parse, dumper=_dump)
    except RuntimeError as exc:
        if config is None:
            return f"failed: {exc}"
        return f"failed: {exc}; ug's relay keeps running until copilotInferenceUrl is removed"
    if config is None:
        return "not set up"
    if _ours(managed_url(), config):
        path = copilot_managed_settings_path()
        return (
            f"failed: {path} still points {URL_KEY} at ug's relay, so ug keeps it running. "
            "Have an administrator remove the key, then run `ug revert` again"
        )
    try:
        login_service.disable(copilot_app_relay.LISTENER)
    except (OSError, RuntimeError) as exc:
        return f"failed: ug couldn't stop {_SERVICE_DESCRIPTION}: {exc}"
    copilot_app_relay.status_path().unlink(missing_ok=True)
    return "removed"


def set_up_for(provider: str) -> bool:
    """Whether ug's relay is configured for ``provider``."""
    config = copilot_app_relay.load_config()
    return config is not None and config.provider_service == provider


def set_up() -> bool:
    """Whether ug has its relay configured for the app."""
    return copilot_app_relay.load_config() is not None


def status(provider: str) -> InferenceStatus:
    config = copilot_app_relay.load_config()
    warnings: list[str] = []
    notes: list[str] = []
    rerun = "Run `ug configure --agents copilot` again."
    if config is None or config.provider_service != provider:
        return InferenceStatus(
            False, (f"ug's relay for the GitHub Copilot app isn't set up. {rerun}",)
        )
    url = managed_url()
    ours = url == copilot_app_relay.inference_url(config)
    holder, served = login_service.probe()
    if not ours:
        warnings.append(
            f"GitHub Copilot's managed {URL_KEY} doesn't point at ug's relay, so the GitHub "
            f"Copilot models of this machine's Copilot clients go to GitHub directly. {rerun}"
        )
    if holder == "other":
        warnings.append(
            f"Another program holds 127.0.0.1:{login_service.port()}, the port of ug's login "
            f"service. Stop it, or set {login_service.PORT_ENV} to a free port. {rerun}"
        )
    elif holder == "down" or copilot_app_relay.LISTENER not in served:
        warnings.append(
            f"{_SERVICE_DESCRIPTION} isn't running"
            + (
                ", so the built-in GitHub Copilot turns of the app, Copilot CLI and VS Code on "
                "this machine fail"
                if ours
                else ""
            )
            + f". {rerun}"
        )
    elif holder == "stale":
        warnings.append(f"ug's login service runs an earlier ug. {rerun}")
    if ours:
        notes.append(
            f"GitHub Copilot's managed {URL_KEY} is machine-wide: the app, Copilot CLI and VS Code "
            "send their built-in GitHub Copilot model turns to ug's relay, for every user of this "
            "machine (the relay serves only you)."
        )
    last = copilot_app_relay.read_status().get("last_turn")
    if isinstance(last, dict) and isinstance(last.get("time"), str):
        notes.append(f"Last relayed turn: {last['time']} ({last.get('status')})")
    else:
        notes.append("Last relayed turn: none yet")
    return InferenceStatus(
        ours and holder in ("ours", "stale") and copilot_app_relay.LISTENER in served,
        tuple(warnings),
        tuple(notes),
    )


def check_launch(workspace: str, provider: str) -> str | None:
    """Check, before a seat-relay Copilot CLI or VS Code session starts, where the machine's
    managed ``copilotInferenceUrl`` sends the session's built-in model turns: it outranks the
    session's own relay for them. Returns why the session must not start, else None (it may warn).

    Refuses when the URL names ug's relay but another program holds its port, which would receive
    the session's GitHub token, or when ug's login service can't be started there."""
    url = managed_url()
    if url is None:
        return None
    config = copilot_app_relay.load_config()
    if not _ours(url, config):
        print_warning(
            f"GitHub Copilot's managed {URL_KEY} on this machine sends Copilot's built-in model "
            f"turns to {urlsplit(url).netloc or url}, not through {provider}."
        )
        return None
    assert config is not None
    where = urlsplit(url).netloc
    if urlsplit(url).port != login_service.port():
        return (
            f"This machine's managed {URL_KEY} names {where}, but ug's login service runs on "
            f"127.0.0.1:{login_service.port()}, so GitHub Copilot would send your GitHub token to "
            "whatever holds that port. Run `ug configure --agents copilot`."
        )
    state = login_service.ensure_running(copilot_app_relay.LISTENER)
    if state == "other":
        return (
            f"Another program holds {where}, where this machine's managed {URL_KEY} sends "
            "GitHub Copilot's built-in model turns and your GitHub token, so ug won't start "
            "Copilot. Stop that program, then run `ug status`."
        )
    if state == "down":
        return (
            f"ug's login service isn't answering on {where}, where this machine's managed "
            f"{URL_KEY} sends GitHub Copilot's built-in model turns, so they would fail. Run "
            "`ug status`, then `ug configure --agents copilot`."
        )
    if config.provider_service != provider or config.workspace.rstrip("/") != workspace.rstrip("/"):
        print_warning(
            f"This machine's built-in GitHub Copilot model turns go through "
            f"{config.provider_service} on {config.workspace} (ug's relay for the GitHub Copilot "
            f"app), not {provider}: GitHub Copilot's managed {URL_KEY} outranks this session's "
            "relay for them."
        )
    return None
