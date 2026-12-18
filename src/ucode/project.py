"""Project selection for the ``project`` request tag.

A launch's project comes, highest first, from ``ug --project`` (exported as ``UG_PROJECT``),
an inherited ``UG_PROJECT``, or the nearest ``.ug/config.toml`` with ``project = "..."`` in the
working directory or one of its parents. The request-tag helper
(:mod:`ucode.agents.request_tags`) sets only the tag's ``project`` key from ``UG_PROJECT``.
When the workspace publishes a list of projects, a launch with any other project is refused.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import tomlkit
import tomlkit.exceptions

from ucode.constants import (
    PROJECT_CONFIG_RELATIVE_PATH,
    UG_AVAILABLE_PROJECTS_ENV_VAR,
    UG_PROJECT_ENV_VAR,
)
from ucode.ui import print_warning_err

PROJECT_SOURCE_ENV = "env"
PROJECT_SOURCE_FILE = "file"


@dataclass(frozen=True)
class ProjectSelection:
    """The selected project and where it came from (``env`` or ``file``)."""

    name: str
    source: str
    path: Path | None = None

    def describe_source(self) -> str:
        if self.source == PROJECT_SOURCE_FILE and self.path is not None:
            return str(self.path)
        return UG_PROJECT_ENV_VAR


def _clean_name(value: object) -> str | None:
    name = value.strip() if isinstance(value, str) else ""
    if not name or "\n" in name or "\r" in name:
        return None
    return name


def _read_project_file(path: Path) -> str | None:
    """The ``project`` value of one config file; None (warning) when it is unusable."""
    try:
        doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, tomlkit.exceptions.TOMLKitError) as exc:
        print_warning_err(f"Ignoring {path}: not readable TOML ({type(exc).__name__}).")
        return None
    if "project" not in doc:
        return None
    raw = doc.get("project")
    name = _clean_name(raw.unwrap() if hasattr(raw, "unwrap") else raw)
    if name is None:
        print_warning_err(
            f'Ignoring {path}: `project` must be a non-empty string, e.g. project = "my-project".'
        )
    return name


def find_project_file(start: Path) -> tuple[Path, str] | None:
    """The nearest ``.ug/config.toml`` at or above ``start`` that names a project."""
    try:
        directories = (start, *start.parents)
    except (OSError, ValueError, RuntimeError):
        return None
    for directory in directories:
        path = directory / PROJECT_CONFIG_RELATIVE_PATH
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        name = _read_project_file(path)
        if name is not None:
            return path, name
    return None


def resolve_project(
    env: Mapping[str, str] | None = None, cwd: Path | None = None
) -> ProjectSelection | None:
    """The launch's project: ``UG_PROJECT`` (set by ``--project`` too), else the nearest file."""
    source = os.environ if env is None else env
    raw = source.get(UG_PROJECT_ENV_VAR)
    if raw is not None and raw.strip():
        name = _clean_name(raw)
        if name is None:
            raise ValueError(f"{UG_PROJECT_ENV_VAR} must be a single-line project name.")
        return ProjectSelection(name, PROJECT_SOURCE_ENV)
    try:
        start = cwd if cwd is not None else Path.cwd()
    except OSError:
        return None
    found = find_project_file(start)
    if found is None:
        return None
    path, name = found
    return ProjectSelection(name, PROJECT_SOURCE_FILE, path)


def validate_project(selection: ProjectSelection | None, available: Sequence[str]) -> str | None:
    """An actionable error when the workspace publishes projects and ``selection`` is not one."""
    if selection is None or not available or selection.name in available:
        return None
    return (
        f"Project {selection.name!r} (from {selection.describe_source()}) is not one of this "
        f"workspace's projects: {', '.join(available)}. Pick one with `ug --project <name>` or "
        f"`{UG_PROJECT_ENV_VAR}`, or fix the `project` in {PROJECT_CONFIG_RELATIVE_PATH}."
    )


def apply_project_environment(
    selection: ProjectSelection | None,
    available: Sequence[str],
    environ: MutableMapping[str, str] | None = None,
) -> None:
    """Export the selected project and published list for the agent and its children."""
    target = os.environ if environ is None else environ
    if selection is not None:
        target[UG_PROJECT_ENV_VAR] = selection.name
    target[UG_AVAILABLE_PROJECTS_ENV_VAR] = json.dumps(list(available))
