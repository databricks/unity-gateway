"""Choose, install and verify the ug that a Sandbox runs for `ug cloud`.

By default (`auto`) the Sandbox keeps its image's own ug when that ug can report its coding agent
config; an image whose ug cannot falls back to the same build as this machine, installed as a uv
tool under `~/.local/bin`, which the image's own ug (in system dist-packages) never shadows. The
only install source is the public GitHub repository: directly, as a wheel built from the local
checkout, or — for a plain release installed from a package index (see PYPI.md) — as that
release's tag. A package index is never the install source, so every installed build traces to a
commit or tag.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from urllib.parse import unquote, urlparse

from ucode import tls
from ucode.os_compatibility.subprocess_cross_os import run

ENV_VAR = "UG_CLOUD_UG_VERSION"
GIT_URL = "https://github.com/databricks/unity-gateway"
DIST_NAME = "unity-gateway"
INSTALL_TIMEOUT_SECONDS = 300
AUTO_SPEC = "auto"
LOCAL_SPEC = "local"
IMAGE_SPEC = "image"

# Remote shell text; `$HOME` is expanded by the Sandbox's own shell, never by ug.
MANAGED_BIN_DIR = "$HOME/.local/bin"
MANAGED_UG = f"{MANAGED_BIN_DIR}/ug"
# Removes the managed-ug directory from a login shell's PATH: Debian's `~/.profile` prepends
# `~/.local/bin` once the directory exists, so `--ug-version image` would otherwise run a managed
# ug that an earlier launch installed on a reused Sandbox.
STRIP_MANAGED_PATH = 'd="$HOME/.local/bin"; p="${PATH//$d:}"; export PATH="${p%:$d}"'
MARKER_PATH = "$HOME/.local/state/ug-cloud/ug-origin.json"
WHEEL_DIR = "$HOME/.cache/ug-cloud"
# What the probe's `executable` must end with for a launch to use the managed ug.
MANAGED_UG_SUFFIX = "/.local/bin/ug"

_REF_RE = re.compile(r"[A-Za-z0-9._/+-]+")
_RELEASE_RE = re.compile(r"v?(\d+\.\d+\.\d+)")
_FINAL_RELEASE_RE = re.compile(r"\d+\.\d+\.\d+")
_FULL_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_HEX_RE = re.compile(r"[0-9a-f]{7,40}")
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+[0-9A-Za-z.+-]*")
_LOCAL_COMMIT_RE = re.compile(r"\+(?:\d+\.)?g([0-9a-f]+)$")
_WHEEL_RE = re.compile(r"unity_gateway-(?P<version>[^-]+)-[^-]+-[^-]+-[^-]+\.whl")
_OFFICIAL_REMOTE_RE = re.compile(
    r"(?i)(?:https?://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"databricks/unity-gateway(?:\.git)?/?"
)
_NETWORK_FAILURE_RE = re.compile(
    r"(?i)could not resolve|failed to (?:fetch|connect|download)|connection (?:refused|reset|timed out)"
    r"|network is unreachable|timed out|unable to access|tls|ssl|certificate|github\.com"
)


class VersionSpecError(ValueError):
    """An unusable `--ug-version`; the message says what is accepted."""


@dataclass(frozen=True)
class UgVersionSpec:
    kind: str  # "auto" | "local" | "image" | "release" | "git"
    ref: str | None  # release tag or git ref
    text: str  # as the user wrote it, normalized

    def __str__(self) -> str:
        return self.text


_ACCEPTED = (
    "Use auto (default), local, image, an exact release such as 0.2.1, or "
    "git:<branch, tag or commit>."
)


def _valid_ref(ref: str) -> bool:
    return bool(_REF_RE.fullmatch(ref)) and not ref.startswith(("-", "/")) and ".." not in ref


def parse_spec(raw: str | None) -> UgVersionSpec:
    """Parse and validate. Everything accepted here may be placed in a remote command."""
    text = (raw or "").strip()
    if not text or text.lower() == AUTO_SPEC:
        return UgVersionSpec("auto", None, AUTO_SPEC)
    if text.lower() == LOCAL_SPEC:
        return UgVersionSpec("local", None, LOCAL_SPEC)
    if text.lower() == IMAGE_SPEC:
        return UgVersionSpec("image", None, IMAGE_SPEC)
    if text.lower().startswith("git:"):
        ref = text[4:]
        if not _valid_ref(ref):
            raise VersionSpecError(
                f"Invalid git ref in --ug-version {text!r}: use letters, digits and . _ / + - "
                "only, without a leading - or ... " + _ACCEPTED
            )
        return UgVersionSpec("git", ref, f"git:{ref}")
    match = _RELEASE_RE.fullmatch(text)
    if match:
        return UgVersionSpec("release", f"v{match[1]}", match[1])
    raise VersionSpecError(f"Invalid --ug-version {text!r}. {_ACCEPTED}")


@dataclass(frozen=True)
class InstallPlan:
    source: str  # "git" | "release" | "wheel"
    label: str  # for messages, names the source
    rev: str | None = None  # commit or tag, for git and release
    requirement: str | None = None  # uv requirement for git and release
    expected_version: str | None = None
    wheel: Path | None = None
    sha256: str | None = None

    @property
    def cacheable(self) -> bool:
        """Whether a matching marker proves the Sandbox's ug is this exact build."""
        if self.source == "git":
            return bool(self.rev and _FULL_COMMIT_RE.fullmatch(self.rev))
        return True


def _git_requirement(ref: str) -> str:
    return f"{DIST_NAME} @ git+{GIT_URL}@{ref}"


def _git_plan(ref: str) -> InstallPlan:
    return InstallPlan("git", f"git {ref}", rev=ref, requirement=_git_requirement(ref))


def _unresolvable(reason: str) -> VersionSpecError:
    return VersionSpecError(
        f"Cannot tell which ug build this machine runs ({reason}), so the Sandbox's ug cannot be "
        "matched. Reinstall ug locally with `ug upgrade`, or pass --ug-version 0.2.1, "
        "--ug-version git:<ref> or --ug-version image."
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _wheel_plan(wheel: Path) -> InstallPlan:
    match = _WHEEL_RE.fullmatch(wheel.name)
    if not match:
        raise _unresolvable(f"unexpected wheel name {wheel.name}")
    return InstallPlan(
        "wheel",
        f"wheel {wheel.name}",
        expected_version=match["version"],
        wheel=wheel,
        sha256=_sha256(wheel),
    )


def _git(path: Path, *args: str) -> str | None:
    """Output of a git query in ``path``; None when git or the query fails."""
    try:
        result = run(
            ["git", "-C", str(path), *args],
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


@dataclass(frozen=True)
class _Checkout:
    head: str
    clean: bool
    pushed: bool


def _inspect_checkout(path: Path) -> _Checkout | None:
    head = (_git(path, "rev-parse", "HEAD") or "").strip()
    if not _FULL_COMMIT_RE.fullmatch(head):
        return None
    # Everything a wheel packages: the sources, the force-included skills, and the metadata.
    changes = _git(
        path,
        "status",
        "--porcelain",
        "--untracked-files=normal",
        "--",
        "src",
        "skills",
        "pyproject.toml",
    )
    urls = _git(path, "config", "--get-regexp", r"^remote\..*\.url$") or ""
    pushed = False
    for line in urls.splitlines():
        key, _, url = line.partition(" ")
        remote = key.removeprefix("remote.").removesuffix(".url")
        if remote and _OFFICIAL_REMOTE_RE.fullmatch(url.strip()):
            contained = _git(path, "branch", "-r", "--contains", head, "--list", f"{remote}/*")
            pushed = pushed or bool((contained or "").strip())
    return _Checkout(head, clean=changes is not None and not changes.strip(), pushed=pushed)


def _build_wheel(checkout: Path, out_dir: Path) -> Path:
    try:
        result = run(
            ["uv", "build", "--wheel", "--out-dir", str(out_dir), str(checkout)],
            env=tls.uv_environment(),
            capture_output=True,
            text=True,
            timeout=INSTALL_TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        raise RuntimeError(
            "uv is needed to build this machine's ug for the Sandbox and was not found. Install "
            "uv, or pass --ug-version 0.2.1, --ug-version git:<ref> or --ug-version image."
        ) from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"Building this machine's ug timed out after {INSTALL_TIMEOUT_SECONDS} seconds."
        ) from None
    wheels = sorted(out_dir.glob("*.whl"))
    if result.returncode != 0 or len(wheels) != 1:
        detail = (result.stderr or result.stdout or "").strip().splitlines()[-3:]
        raise RuntimeError(
            "Could not build this machine's ug for the Sandbox"
            + (f": {' '.join(detail)}" if detail else ".")
            + " Pass --ug-version 0.2.1, --ug-version git:<ref> or --ug-version image instead."
        )
    return wheels[0]


def _plan_from_checkout(
    path: Path, *, editable: bool, installed_version: str | None, stack: contextlib.ExitStack
) -> InstallPlan:
    info = _inspect_checkout(path)
    if info is None:
        raise _unresolvable(f"{path} is not a git checkout")
    hint = _LOCAL_COMMIT_RE.search(installed_version or "")
    if not editable and hint and not info.head.startswith(hint[1]):
        # A copy installed from this directory earlier; the checkout has moved on since.
        raise _unresolvable(
            f"the installed ug was built from commit {hint[1]}, but {path} is now at {info.head[:8]}"
        )
    if info.clean and info.pushed:
        return _git_plan(info.head)
    tmp = Path(tempfile.mkdtemp(prefix="ug-cloud-wheel-"))
    stack.callback(shutil.rmtree, tmp, True)
    return _wheel_plan(_build_wheel(path, tmp))


def _distribution() -> metadata.Distribution | None:
    for name in (DIST_NAME, "ucode"):
        try:
            return metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue
    return None


def _direct_url(dist: metadata.Distribution) -> dict | None:
    try:
        data = json.loads(dist.read_text("direct_url.json") or "null")
    except (ValueError, OSError):
        return None
    return data if isinstance(data, dict) else None


def _source_checkout() -> Path | None:
    """The checkout this process imports ug from, for a run with no installed metadata."""
    import ucode

    package = Path(ucode.__file__).resolve().parent
    root = package.parent.parent
    if (
        package.name == "ucode"
        and package.parent.name == "src"
        and (root / "pyproject.toml").is_file()
    ):
        return root
    return None


def _final_release(version: str | None) -> str | None:
    """The plain release version, when the installed ug is exactly a published release.

    An install from a package index (PYPI.md's `uv tool install unity-gateway`) records no source,
    but a final release names the tag it was built from. Dev and prerelease versions carry a
    suffix and no recoverable source.
    """
    if not version or not _FINAL_RELEASE_RE.fullmatch(version):
        return None
    return version


def _tag_exists(ref: str) -> bool:
    """Whether the official repository has ``ref``, checked without a local checkout."""
    try:
        result = run(
            ["git", "ls-remote", GIT_URL, ref],
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


def _release_plan(version: str) -> InstallPlan:
    """The plan for a release the machine's own version names. The tag is confirmed to exist
    before it is used, so an unpublished version refuses here instead of failing in the Sandbox."""
    ref = f"v{version}"
    if not _tag_exists(ref):
        raise _unresolvable(f"version {version} has no {ref} tag in the official repository")
    return InstallPlan(
        "release",
        f"release {version}",
        rev=ref,
        requirement=_git_requirement(ref),
        expected_version=version,
    )


def _plan_from_local(stack: contextlib.ExitStack) -> InstallPlan:
    dist = _distribution()
    direct = _direct_url(dist) if dist else None
    version = dist.version if dist else None
    if direct:
        url = str(direct.get("url") or "")
        vcs = direct.get("vcs_info")
        if isinstance(vcs, dict) and vcs.get("vcs") == "git":
            commit = str(vcs.get("commit_id") or "")
            if _OFFICIAL_REMOTE_RE.fullmatch(url) and _FULL_COMMIT_RE.fullmatch(commit):
                return _git_plan(commit)
            raise _unresolvable(
                "it was installed from a git source other than the official repository"
            )
        if url.startswith("file://"):
            path = Path(unquote(urlparse(url).path))
            dir_info = direct.get("dir_info")
            if isinstance(dir_info, dict):
                if not path.is_dir():
                    raise _unresolvable(f"its source directory {path} no longer exists")
                return _plan_from_checkout(
                    path,
                    editable=dir_info.get("editable") is True,
                    installed_version=version,
                    stack=stack,
                )
            if path.suffix == ".whl" and path.is_file():
                return _wheel_plan(path)
            raise _unresolvable(f"it was installed from {path}, which no longer exists")
    root = _source_checkout()
    if root is not None:
        return _plan_from_checkout(root, editable=True, installed_version=version, stack=stack)
    release = _final_release(version)
    if release is not None:
        return _release_plan(release)
    raise _unresolvable("no git or file source is recorded for the installed ug")


def resolve_plan(spec: UgVersionSpec, stack: contextlib.ExitStack) -> InstallPlan | None:
    """What to install for ``spec``, or None to keep the image's ug.

    `auto` raises here: the launcher resolves its fallback plan (a `local` spec) itself, only
    after probing the Sandbox image's ug, so no local wheel is built for an image whose ug needs
    none. A wheel built from the local checkout lives in a temp directory that ``stack`` removes.
    Raises VersionSpecError when this machine's ug build cannot be identified.
    """
    if spec.kind == "auto":
        raise ValueError("auto must be resolved by the launcher after probing the image's ug")
    if spec.kind == "image":
        return None
    if spec.kind == "release":
        assert spec.ref is not None
        return InstallPlan(
            "release",
            f"release {spec.text}",
            rev=spec.ref,
            requirement=_git_requirement(spec.ref),
            expected_version=spec.text,
        )
    if spec.kind == "git":
        assert spec.ref is not None
        return _git_plan(spec.ref)
    return _plan_from_local(stack)


def version_matches(plan: InstallPlan, reported: str) -> bool:
    """Whether the Sandbox's reported ug version can belong to ``plan``."""
    if not _VERSION_RE.fullmatch(reported):
        return False
    if plan.expected_version is not None:
        return reported == plan.expected_version
    hint = _LOCAL_COMMIT_RE.search(reported)
    if plan.source == "git" and plan.rev and _HEX_RE.fullmatch(plan.rev):
        # A tagged commit reports the plain tag, which carries no commit to compare.
        return plan.rev.startswith(hint[1]) if hint else "+" not in reported
    return True


def _cache_hit(plan: InstallPlan, reported: str, marker: dict) -> bool:
    if not plan.cacheable or marker.get("source") != plan.source:
        return False
    if marker.get("version") != reported or not version_matches(plan, reported):
        return False
    if plan.source == "wheel":
        return marker.get("sha256") == plan.sha256
    return marker.get("rev") == plan.rev


# `remote(script, timeout=..., stdin_path=...)` runs a script in the Sandbox's login shell and
# returns its stdout, raising RuntimeError on a failure.
Remote = Callable[..., str]


@dataclass(frozen=True)
class RemoteUg:
    managed: bool
    version: str | None
    how: str  # "installed" | "matched" | "image"


def _managed_state(remote: Remote) -> tuple[str, dict]:
    """The managed ug's version (empty when absent) and its install marker."""
    output = remote(
        f'v=""; [ -x "{MANAGED_UG}" ] && v=$("{MANAGED_UG}" --version 2>/dev/null | tail -n 1); '
        f'echo "UG_VERSION=$v"; cat "{MARKER_PATH}" 2>/dev/null || true',
        timeout=60,
    )
    lines = output.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("UG_VERSION="):
            try:
                marker = json.loads("\n".join(lines[index + 1 :]) or "null")
            except ValueError:
                marker = None
            return line.removeprefix("UG_VERSION=").strip(), marker if isinstance(
                marker, dict
            ) else {}
    return "", {}


def _upload(remote: Remote, plan: InstallPlan) -> str:
    wheel = plan.wheel
    assert wheel is not None and plan.sha256 is not None
    name = shlex.quote(wheel.name)
    target = f'"{WHEEL_DIR}"/{name}'
    remote(
        f'mkdir -p "{WHEEL_DIR}" && cat > {target}.part && '
        f"printf '%s  %s\\n' {plan.sha256} {target}.part | sha256sum -c --quiet - && "
        f"mv -f {target}.part {target} && "
        f"find \"{WHEEL_DIR}\" -maxdepth 1 -name '*.whl' ! -name {name} -delete",
        timeout=INSTALL_TIMEOUT_SECONDS,
        stdin_path=wheel,
    )
    return target


_NO_UV_MESSAGE = "uv is not installed in this Sandbox."


def _install_script(requirement: str) -> str:
    return (
        f"command -v uv >/dev/null || {{ echo '{_NO_UV_MESSAGE}' >&2; exit 127; }}; "
        f'export UV_TOOL_BIN_DIR="{MANAGED_BIN_DIR}"; '
        f'rm -f "{MARKER_PATH}"; '
        f"uv tool install --force --reinstall-package {DIST_NAME} {requirement} >&2 && "
        f'"{MANAGED_UG}" --version'
    )


def _install_failure(plan: InstallPlan, detail: str) -> RuntimeError:
    tail = " ".join(detail.strip().splitlines()[-4:])
    network = plan.source != "wheel" and bool(_NETWORK_FAILURE_RE.search(detail))
    return RuntimeError(
        f"Could not install ug ({plan.label}) in the Sandbox"
        + (": it could not reach github.com" if network else "")
        + (f" ({tail})" if tail else "")
        + ". Retry, or pass --ug-version image to use the Sandbox image's ug."
    )


def _install(remote: Remote, plan: InstallPlan) -> str:
    try:
        if plan.source == "wheel":
            requirement = _upload(remote, plan)
        else:
            assert plan.requirement is not None
            requirement = shlex.quote(plan.requirement)
        output = remote(_install_script(requirement), timeout=INSTALL_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"Installing ug ({plan.label}) in the Sandbox timed out after "
            f"{INSTALL_TIMEOUT_SECONDS} seconds. Retry, or pass --ug-version image to use the "
            "Sandbox image's ug."
        ) from None
    except RuntimeError as exc:
        if _NO_UV_MESSAGE in str(exc):
            raise RuntimeError(
                "This Sandbox image has no uv, which ug cloud uses to install ug "
                f"({plan.label}). Use an image based on the default agent image or one that "
                "includes uv. If the image already has a working ug, pass --ug-version image."
            ) from None
        raise _install_failure(plan, str(exc)) from None
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    reported = lines[-1] if lines else ""
    if not version_matches(plan, reported):
        raise RuntimeError(
            f"The Sandbox's ug reports version {reported or 'none'} after installing ug "
            f"({plan.label}), which does not match what was installed. Launch refused before the "
            "agent started. Retry, or pass --ug-version image to use the Sandbox image's ug."
        )
    return reported


def _write_marker(remote: Remote, plan: InstallPlan, version: str) -> None:
    marker = {
        "version": version,
        "source": plan.source,
        **({"rev": plan.rev} if plan.rev else {}),
        **({"sha256": plan.sha256} if plan.sha256 else {}),
    }
    remote(
        f'mkdir -p "$(dirname "{MARKER_PATH}")" && '
        f'printf "%s\\n" {shlex.quote(json.dumps(marker, sort_keys=True))} > "{MARKER_PATH}"',
        timeout=60,
    )


def ensure_remote_ug(remote: Remote, plan: InstallPlan) -> RemoteUg:
    """Make the Sandbox's managed ug match ``plan``, installing only when it does not already.

    Raises RuntimeError when the install fails or the Sandbox then reports a different version,
    so a launch never proceeds with a ug it could not verify.
    """
    reported, marker = _managed_state(remote)
    if reported and _cache_hit(plan, reported, marker):
        return RemoteUg(True, reported, "matched")
    reported = _install(remote, plan)
    _write_marker(remote, plan, reported)
    return RemoteUg(True, reported, "installed")
