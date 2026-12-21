"""GitHub Copilot's managed ``copilotInferenceUrl``, which points the GitHub Copilot app's own
GitHub Copilot models at ug's seat relay (:mod:`ucode.copilot_seat_relay`) on Copilot runtimes
that refuse the plugin's redirect (1.0.119 and later).

The setting is device-wide: every Copilot client on the machine that reads managed settings (the
app, Copilot CLI, VS Code's agent host) sends its built-in inference there, for every local user,
and the relay serves only the user who configured it. ug only writes the setting once its relay
answers, never replaces a ``copilotInferenceUrl`` it didn't write, and the relay stops only after
the setting is gone: with the setting and no relay, built-in turns fail rather than go to GitHub.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from ucode import copilot_seat_relay
from ucode.config_io import is_dry_run
from ucode.constants import LOOPBACK_HOST
from ucode.managed_files import (
    ManagedFileWriteUnavailable,
    copilot_managed_settings_path,
    managed_settings_skipped,
    read_managed_file,
    reconcile_managed_file,
    revert_managed_file,
)
from ucode.ui import print_note

DISPLAY = "GitHub Copilot"
# The managed-backup manifest's name for this file.
TOOL = "copilot"
URL_KEY = "copilotInferenceUrl"
AUTH_PROVIDER_KEY = "copilotInferenceAuthProvider"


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


def _ours_port(url: object, config: copilot_seat_relay.RelayConfig | None) -> int | None:
    """The port of ``url`` when it is one ug wrote for its seat relay: the current
    ``/copilot-seat-relay`` form or an earlier relay's ``/<path secret>``, on any port."""
    if config is None or not isinstance(url, str):
        return None
    prefix = f"http://{LOOPBACK_HOST}:"
    port, _, path = url.removeprefix(prefix).partition("/")
    paths = {copilot_seat_relay.PREFIX.strip("/"), copilot_seat_relay.legacy_secret()}
    if not url.startswith(prefix) or not port.isdigit() or path not in paths:
        return None
    return int(port)


MACHINE_WIDE_NOTE = (
    f"GitHub Copilot's managed {URL_KEY} is machine-wide: the app, Copilot CLI and VS Code "
    "send their built-in GitHub Copilot model turns to ug's seat relay, for every user of "
    "this machine (the relay serves only you)."
)


def _ours(url: object, config: copilot_seat_relay.RelayConfig | None) -> bool:
    return _ours_port(url, config) is not None


def managed_port(config: copilot_seat_relay.RelayConfig) -> int | None:
    """The port the managed ``copilotInferenceUrl`` names, when it names ``config``'s relay."""
    return _ours_port(managed_url(), config)


def configure() -> str | None:
    """Point the managed ``copilotInferenceUrl`` at ug's seat relay, which must already serve.

    Returns None once it does, else why not (problems only warn)."""
    if is_dry_run():
        print_note("Dry run: GitHub Copilot's managed copilotInferenceUrl isn't changed.")
        return "dry run"
    if managed_settings_skipped():
        return (
            "it needs GitHub Copilot's machine-wide managed settings, which this run doesn't "
            "write (`--user`, UG_SKIP_OS_SETTINGS or a published configuration)"
        )
    config = copilot_seat_relay.load_config()
    if config is None:
        return f"ug's {copilot_seat_relay.DISPLAY} isn't set up"
    try:
        managed = _managed()
    except RuntimeError as exc:
        return str(exc)
    if managed is None:
        return "this platform has no GitHub Copilot managed settings"
    path, doc = managed
    current = doc.get(URL_KEY)
    if current is not None and not _ours(current, config):
        return f"{path} already sets {URL_KEY} to another gateway, and ug leaves it"
    if AUTH_PROVIDER_KEY in doc:
        return (
            f"{path} sets {AUTH_PROVIDER_KEY}, which would replace the GitHub token the relay "
            "needs, and ug leaves it"
        )
    url = copilot_seat_relay.url(config)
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
        print_note(
            f'To finish, an administrator sets "{URL_KEY}": "{url}" in {path} '
            "(or delivers it through device management)."
        )
        return f"ug couldn't update {path}: {exc}"
    return None


def remove() -> str:
    """Take ug's ``copilotInferenceUrl`` out of the managed settings. Returns a summary for revert:
    "failed: ..." while the URL still names ug's relay, which must then keep running."""
    if is_dry_run():
        return "dry run"
    from ucode.published_agent_config import copilot_managed_settings_owned

    config = copilot_seat_relay.load_config()
    if copilot_managed_settings_owned():
        # The managed run rebuilds the file without ug's URL; restoring a per-user backup over
        # it would undo the admin's settings.
        status = "unchanged"
    else:
        try:
            status = revert_managed_file(TOOL, display=DISPLAY, parser=_parse, dumper=_dump)
        except RuntimeError as exc:
            return f"failed: {exc}"
    if _ours(managed_url(), config):
        path = copilot_managed_settings_path()
        return (
            f"failed: {path} still points {URL_KEY} at ug's seat relay, so ug keeps it running. "
            "Have an administrator remove the key, then run `ug revert` again"
        )
    return "not set up" if status == "unchanged" else "removed"


def status() -> InferenceStatus:
    """The app's view: whether the managed URL reaches ug's serving seat relay."""
    config = copilot_seat_relay.load_config()
    rerun = "Run `ug configure --agents copilot` again."
    serving, warnings, notes = copilot_seat_relay.status()
    if config is None:
        return InferenceStatus(False, warnings, notes)
    ours = managed_url() == copilot_seat_relay.url(config)
    extra: list[str] = []
    if not ours:
        extra.append(
            f"GitHub Copilot's managed {URL_KEY} doesn't point at ug's seat relay, so the GitHub "
            f"Copilot app's own models go to GitHub directly. {rerun}"
        )
    shared = (MACHINE_WIDE_NOTE,) if ours else ()
    return InferenceStatus(ours and serving, (*extra, *warnings), (*shared, *notes))
