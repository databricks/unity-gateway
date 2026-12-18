"""Versioned demo content, kept outside the CLI distribution."""

from __future__ import annotations

import math
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import Any

from ucode.install_source import DIST_NAME, FULL_COMMIT, direct_url, official_git_commit
from ucode.install_source import GIT_URL as DEMO_REPO_URL
from ucode.os_compatibility.subprocess_cross_os import run

DEMO_CONTENT_PATH = "demo/smart-router"
SAFE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}\Z")


@dataclass(frozen=True)
class DemoTask:
    id: str
    title: str
    size: str
    kind: str
    timeout_seconds: int
    max_turns: int
    estimate_usd: float


@dataclass(frozen=True)
class Manifest:
    name: str
    project_dir: str
    python_min: tuple[int, int]
    project_check: list[str]
    default_tasks: list[str]
    expected_route_models: dict[str, list[str]]
    tasks: list[DemoTask]
    controlled_delegation: bool = False
    response_aliases: dict[str, str] = field(default_factory=dict)
    main_models: dict[str, str] = field(default_factory=dict)

    def select(self, tasks: str | None = None, *, all_tasks: bool = False) -> list[DemoTask]:
        if tasks is not None and all_tasks:
            raise ValueError("Use --tasks or --all, not both.")
        ids = tasks.split(",") if tasks is not None else self.default_tasks
        if all_tasks:
            ids = [task.id for task in self.tasks]
        aliases = {task.id.split("-")[0]: task.id for task in self.tasks}
        ids = list(dict.fromkeys(aliases.get(value.strip(), value.strip()) for value in ids))
        unknown = set(ids) - {task.id for task in self.tasks}
        if unknown or not ids:
            raise ValueError(f"Unknown or empty task selection: {', '.join(sorted(unknown))}")
        by_id = {task.id: task for task in self.tasks}
        return [by_id[value] for value in ids]


def _strings(value: Any, name: str, *, nonempty: bool = False) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
        raise ValueError(f"{name} must be an argv/string list.")
    if nonempty and not value:
        raise ValueError(f"{name} must not be empty.")
    return value


def inside(root: Path, relative: str) -> Path:
    path = root / relative
    if Path(relative).is_absolute() or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Content path escapes the demo repository: {relative}")
    return path


def load_manifest(root: Path) -> Manifest:
    import tomllib

    try:
        raw = tomllib.loads(inside(root, "manifest.toml").read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Invalid demo manifest: {exc}") from exc
    return parse_manifest(root, raw)


def parse_manifest(root: Path, raw: dict) -> Manifest:
    """Apply the same content contract in UG and the offline task validator."""
    try:
        if type(raw.get("schema_version")) is not int or raw["schema_version"] != 1:
            raise ValueError("Unsupported demo manifest schema_version (expected 1).")
        name, project = raw["name"], raw["project_dir"]
        if not isinstance(name, str) or not name.strip() or project != "project":
            raise ValueError("Manifest needs a name and project_dir = 'project'.")
        minimum = raw["python_min"]
        if not isinstance(minimum, str) or not re.fullmatch(r"3\.\d+", minimum):
            raise ValueError("python_min must be a major.minor string, for example '3.12'.")
        check = _strings(raw["project_check"], "project_check", nonempty=True)
        defaults = _strings(raw["default_tasks"], "default_tasks", nonempty=True)
        for harness in ("claude", "codex"):
            if not isinstance(raw["harness"][harness], dict):
                raise ValueError(f"Invalid demo manifest: harness.{harness} must be a table.")
        expected = {
            harness: _strings(raw["harness"][harness].get("expected_route_models", []), harness)
            for harness in ("claude", "codex")
        }
        tasks = []
        for entry in raw["tasks"]:
            task = DemoTask(**entry)
            if not isinstance(task.id, str) or not SAFE_ID.fullmatch(task.id):
                raise ValueError(
                    "Task ids must contain only letters, digits, underscores or dashes."
                )
            if not isinstance(task.title, str) or not task.title.strip():
                raise ValueError(f"Task {task.id} needs a title.")
            if task.size not in ("S", "M", "L") or task.kind not in ("read-only", "fix", "feature"):
                raise ValueError(f"Invalid size/kind for task {task.id}.")
            for value in (task.timeout_seconds, task.max_turns):
                if type(value) is not int or value <= 0:
                    raise ValueError(f"Task {task.id} needs positive integer limits.")
            if (
                isinstance(task.estimate_usd, bool)
                or not isinstance(task.estimate_usd, int | float)
                or not math.isfinite(task.estimate_usd)
                or task.estimate_usd < 0
            ):
                raise ValueError(f"Invalid estimate_usd for task {task.id}.")
            prompt = inside(root, f"tasks/{task.id}/prompt.md")
            if not prompt.is_file() or not prompt.read_text(encoding="utf-8").strip():
                raise ValueError(f"Missing/empty prompt for task {task.id}.")
            inside(root, f"tasks/{task.id}/setup.patch")
            tasks.append(task)
        if not tasks or len({task.id for task in tasks}) != len(tasks):
            raise ValueError("The manifest needs distinct tasks.")
        if not inside(root, project).is_dir():
            raise ValueError("Demo project/ directory is missing.")
        controlled = raw.get("controlled_delegation", False)
        mains = {h: raw["harness"][h].get("main_model", "") for h in expected}
        if type(controlled) is not bool or (
            controlled
            and any(
                not isinstance(m, str) or not re.fullmatch(r"system[.]ai[.][a-zA-Z0-9_-]+", m)
                for m in mains.values()
            )
        ):
            raise ValueError("Set a system.ai main model for each agent.")
        aliases = raw.get("response_aliases", {})
        if not isinstance(aliases, dict) or any(
            not SAFE_ID.fullmatch(alias)
            or not isinstance(target, str)
            or not re.fullmatch(r"system[.]ai[.][a-zA-Z0-9_-]+", target)
            for alias, target in aliases.items()
        ):
            raise ValueError(
                "Invalid demo manifest: expected deployment names mapped to system.ai models."
            )
        manifest = Manifest(
            name,
            project,
            (int(minimum.split(".")[0]), int(minimum.split(".")[1])),
            check,
            defaults,
            expected,
            tasks,
            controlled_delegation=controlled,
            response_aliases=aliases,
            main_models=mains,
        )
        manifest.select()
        return manifest
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Invalid demo manifest: {exc}") from exc


def executable(name: str) -> str:
    value = shutil.which(name)
    if value is None:
        raise RuntimeError(f"{name} is required; install it and retry.")
    return str(Path(value).absolute())


def git(root: Path, *args: str) -> str:
    result = run(
        [executable("git"), "-c", "core.hooksPath=", "-C", str(root), *args],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode:
        raise RuntimeError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def development_source() -> Path | None:
    checkout = Path(__file__).resolve().parents[4]
    candidate = checkout / DEMO_CONTENT_PATH
    return (
        candidate
        if (checkout / "src" / "ucode").is_dir() and (candidate / "manifest.toml").is_file()
        else None
    )


def installed_version() -> str:
    from ucode.telemetry import ug_version

    return ug_version()


def installed_git_commit() -> str | None:
    try:
        direct = direct_url(metadata.distribution(DIST_NAME))
    except metadata.PackageNotFoundError:
        return None
    return official_git_commit(direct) if direct else None


def release_tag(version: str) -> str:
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?", version):
        raise ValueError(
            f"Demo preflight failed: installed build {version!r} is unreleased. Install a published ug release or run from its source checkout."
        )
    return f"v{version}"


@dataclass
class DemoSource:
    root: Path
    commit: str | None
    remote: bool
    checkout: Path | None = None
    ref: str | None = None
    development: bool = False

    @classmethod
    def open(
        cls, destination: Path, source: str | None = None, ref: str | None = None
    ) -> DemoSource:
        # Explicit source/ref are an internal injection boundary, never CLI options.
        if source is None:
            local = development_source()
            if local is not None:
                return cls(local, None, False, development=True)
            ref = installed_git_commit() or release_tag(installed_version())
        elif Path(source).is_dir() and (Path(source) / "manifest.toml").is_file():
            if ref:
                raise ValueError("A local content directory cannot select a git ref.")
            return cls(Path(source).resolve(), None, False, development=True)
        url = source or DEMO_REPO_URL
        revision = ref or "HEAD"
        if revision.startswith("-") or url.startswith("-"):
            raise ValueError("Invalid demo repository or ref.")
        destination.mkdir(mode=0o700, parents=True, exist_ok=False)
        git(destination, "init", "--quiet")
        git(destination, "remote", "add", "origin", url)
        prefix = f"/{DEMO_CONTENT_PATH}"
        git(
            destination,
            "sparse-checkout",
            "set",
            "--no-cone",
            f"{prefix}/manifest.toml",
            f"{prefix}/project/",
            f"{prefix}/tasks/",
        )
        # Check capability before a fetch: git otherwise silently ignores unsupported filters
        # and downloads every blob, including verifier and reference-solution contents.
        expected = revision.lower() if FULL_COMMIT.fullmatch(revision.lower()) else None
        release = source is None and expected is None
        lookup = [f"refs/tags/{revision}", f"refs/tags/{revision}^{{}}"] if release else ["HEAD"]
        capability = run(
            [
                executable("git"),
                "-c",
                "protocol.version=2",
                "-C",
                str(destination),
                "ls-remote",
                "--quiet",
                "origin",
                *lookup,
            ],
            env={**os.environ, "GIT_TRACE_PACKET": "1", "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True,
            text=True,
            timeout=120,
        )
        if capability.returncode:
            raise ValueError(
                f"Demo preflight failed: cannot reach the public unity-gateway repository for {revision}. Check GitHub connectivity and retry."
            )
        if not re.search(r"fetch=[^\n]*\bfilter\b", capability.stderr):
            raise ValueError(
                "Demo preflight failed: the git server does not support partial clone (protocol v2 blob filtering). No content was fetched."
            )
        if release:
            advertised = {
                line.split()[1]: line.split()[0]
                for line in capability.stdout.splitlines()
                if len(line.split()) == 2
            }
            expected = advertised.get(f"refs/tags/{revision}^{{}}") or advertised.get(
                f"refs/tags/{revision}"
            )
            if expected is None:
                raise ValueError(
                    f"Demo preflight failed: release tag {revision} does not exist in unity-gateway. This build may be unreleased; install a published ug release."
                )
        try:
            git(
                destination,
                "fetch",
                "--filter=blob:none",
                "--depth=1",
                "origin",
                f"refs/tags/{revision}" if release else revision,
            )
            git(destination, "checkout", "--quiet", "--detach", "FETCH_HEAD")
        except RuntimeError as exc:
            raise ValueError(
                f"Demo preflight failed: cannot fetch {revision}; check that the revision exists and GitHub is reachable."
            ) from exc
        commit = git(destination, "rev-parse", "HEAD")
        if expected is not None and commit != expected:
            raise ValueError(
                f"Demo repository HEAD does not match the expected commit for {revision}."
            )
        content = destination / DEMO_CONTENT_PATH
        if not (content / "manifest.toml").is_file():
            raise ValueError(
                f"Demo preflight failed: revision {revision} has no demo/smart-router content. Upgrade to a release that includes the demo."
            )
        return cls(content, commit, True, checkout=destination, ref=revision)

    def fetch_verifiers(self) -> None:
        if self.remote:
            git(
                self.checkout or self.root,
                "sparse-checkout",
                "add",
                f"/{DEMO_CONTENT_PATH}/verifiers/",
            )


def copy_project(source: Path, target: Path) -> None:
    def check_entries(directory: str, names: list[str]) -> set[str]:
        ignored = {".git", "__pycache__", ".venv", ".pytest_cache"}.intersection(names)
        for name in names:
            if name in ignored:
                continue
            item = Path(directory) / name
            if item.is_symlink():
                raise ValueError(
                    f"Symlinks are not supported in demo projects: {item.relative_to(source)}"
                )
            if not item.is_file() and not item.is_dir():
                raise ValueError(f"Unsupported demo project entry: {item.relative_to(source)}")
        return ignored

    shutil.copytree(source, target, ignore=check_entries)


def project_check(manifest: Manifest, root: Path) -> None:
    if sys.version_info[:2] < manifest.python_min:
        raise ValueError(
            f"Demo requires Python {'.'.join(map(str, manifest.python_min))} or newer."
        )
    argv = [sys.executable if value == "{python}" else value for value in manifest.project_check]
    argv[0] = str(Path(argv[0]).absolute()) if Path(argv[0]).is_absolute() else executable(argv[0])
    result = run(argv, cwd=root, capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise ValueError(f"Demo project check failed: {result.stdout}\n{result.stderr}")
