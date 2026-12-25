"""Component tests for scripts/uninstall/linux-uninstall.sh, never running as root."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts/uninstall/linux-uninstall.sh"
linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="GNU tools")


def _executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\nset -eu\n" + body)
    path.chmod(0o755)


def _run_sourced(
    snippet: str,
    extra_env: dict[str, str] | None = None,
    cwd: Path | None = None,
    script: Path = SCRIPT,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", f"source {shlex.quote(str(script))}\n{snippet}"],
        capture_output=True,
        text=True,
        env=env,
        cwd=cwd,
    )


def _rewrite_for_sandbox(source: str, root: Path) -> str:
    """Redirect absolute system paths to a temp sandbox without touching $HOME."""
    out_lines = []
    for line in source.splitlines(keepends=True):
        if "grep -qE 'ucode-plugins|ug-model-catalog|" in line:
            out_lines.append(line)
        else:
            out_lines.append(
                re.sub(
                    r"(?<![\w$}])(/usr/local/|/etc/|/root\b|/var/home\b|/home\b|/run/user/)",
                    lambda m: str(root) + m.group(1),
                    line,
                )
            )
    return "".join(out_lines)


def _install_id(mocks: Path, uids: dict[str, int]) -> None:
    lines = ['if [ "$1" = -u ] && [ "$#" -eq 1 ]; then echo 0; exit 0; fi\n']
    for name, uid in uids.items():
        lines.append(f'if [ "$2" = {shlex.quote(name)} ]; then echo {uid}; exit 0; fi\n')
    lines.append("exit 1\n")
    _executable(mocks / "id", "".join(lines))


@pytest.fixture
def sandbox(tmp_path: Path) -> dict[str, object]:
    root = tmp_path / "fs"
    root.mkdir()
    mocks = tmp_path / "mocks"
    mocks.mkdir()
    users_file = root / "etc/passwd"
    users_file.parent.mkdir()
    users_file.write_text("")
    (root / "etc/login.defs").write_text("UID_MIN 500\n")
    runuser_log = tmp_path / "runuser.log"
    setsid_log = tmp_path / "setsid.log"
    setsid_stdin_log = tmp_path / "setsid-stdin.log"
    getent_log = tmp_path / "getent.log"
    _executable(
        mocks / "setsid",
        'printf "%s\\n" "$@" >> "$UG_SETSID_LOG"\n'
        '/usr/bin/readlink /proc/self/fd/0 >> "$UG_SETSID_STDIN_LOG"\n'
        '[ "$1" = -w ] || exit 1\nshift\nexec "$@"\n',
    )
    _executable(
        mocks / "runuser",
        'printf "%s\\n" "$@" >> "$UG_RUNUSER_LOG"\nshift 3\nexec "$@"\n',
    )
    _executable(
        mocks / "getent",
        'printf "%s\\n" "$*" >> "$UG_GETENT_LOG"\n'
        'if [ "$#" -eq 1 ]; then\n'
        '  cat "$UG_USERS_FILE"\n'
        "else\n"
        "  shift\n"
        '  for u in "$@"; do awk -F: -v u="$u" \'$1 == u || $3 == u\' "$UG_USERS_FILE"; done\n'
        "fi\n",
    )
    # The isolated user PATH must not invoke tools installed on the test host.
    for name in ("code", "uv", "systemctl"):
        _executable(mocks / name, "exit 0\n")
    # The machine-wide revert runs ug with HOME=/root; keep the directory present.
    (root / "root").mkdir()
    test_script = tmp_path / "linux-uninstall-sandbox.sh"
    source = _rewrite_for_sandbox(SCRIPT.read_text(), root)
    assert "PATH=$home/.local/bin:" in source, "per-user PATH literal changed; mocks not injected"
    source = source.replace("PATH=$home/.local/bin:", f"PATH=$home/.local/bin:{mocks}:")
    test_script.write_text(source)
    test_script.chmod(0o755)
    return {
        "root": root,
        "mocks": mocks,
        "script": test_script,
        "users_file": users_file,
        "runuser_log": runuser_log,
        "setsid_log": setsid_log,
        "setsid_stdin_log": setsid_stdin_log,
        "getent_log": getent_log,
        "env": {
            "UG_USERS_FILE": str(users_file),
            "UG_RUNUSER_LOG": str(runuser_log),
            "UG_SETSID_LOG": str(setsid_log),
            "UG_SETSID_STDIN_LOG": str(setsid_stdin_log),
            "UG_GETENT_LOG": str(getent_log),
        },
    }


def _set_users(sandbox: dict[str, object], entries: list[tuple[str, int, str]]) -> None:
    """Write the passwd entries the getent mock returns: (name, uid, home)."""
    lines = [f"{name}:x:{uid}:{uid}::{home}:/bin/bash" for name, uid, home in entries]
    lines += [
        "root:x:0:0:root:/root:/bin/bash",
        "daemon:x:1:1::/run:/usr/sbin/nologin",
        "nobody:x:65534:65534:nobody:/nonexistent:/usr/sbin/nologin",
        "nfsnobody:x:65534:65534:nfsnobody:/nonexistent:/usr/sbin/nologin",
        "sysuser:x:120:120::/home/sysuser:/usr/sbin/nologin",
    ]
    sandbox["users_file"].write_text("\n".join(lines) + "\n")  # type: ignore[attr-defined]


def _run_main(
    sandbox: dict[str, object],
    args: str = "--user alice",
    body: str = "",
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run main() from the rewritten script with the mock directory first on PATH."""
    script = sandbox["script"]
    mocks = sandbox["mocks"]
    snippet = (
        f"source {shlex.quote(str(script))}\n"
        f"PATH={shlex.quote(str(mocks))}:$PATH\n"
        "trusted_published_marker() { return 0; }\n"
        f"{body}\n"
        f'trusted_runuser_binary() {{ [ "$1" = {shlex.quote(str(mocks / "runuser"))} ] && return 0; trusted_binary "$1"; }}\n'
        f'trusted_setsid_binary() {{ [ "$1" = {shlex.quote(str(mocks / "setsid"))} ] && return 0; trusted_binary "$1"; }}\n'
        'trusted_home_scan_directory() { [ -d "$1" ] && [ -r "$1" ] && [ -x "$1" ]; }\n'
        f"main {args}"
    )
    full_env = os.environ.copy()
    full_env.update(sandbox["env"])  # type: ignore[arg-type]
    full_env["SUDO_USER"] = ""
    if env:
        full_env.update(env)
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", snippet],
        capture_output=True,
        text=True,
        env=full_env,
        cwd=cwd,
        timeout=timeout,
    )


def _run_sandbox_sourced(
    sandbox: dict[str, object], snippet: str, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    mocks = sandbox["mocks"]
    return _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH\n{snippet}",
        extra_env=sandbox["env"],  # type: ignore[arg-type]
        cwd=cwd,
        script=sandbox["script"],  # type: ignore[arg-type]
    )


def _stub_user_command(revert_rc: int = 0, path: Path | None = None) -> str:
    """Override user privilege switching like the macOS suite, recording per-user runs."""
    pass_through = (
        f'    *) HOME="$h" PATH={shlex.quote(str(path))}:"$PATH" "$@" ;;\n'
        if path
        else '    *) HOME="$h" "$@" ;;\n'
    )
    return (
        "user_command() {\n"
        "  local u=$1 h=$2; shift 2\n"
        '  case "$*" in\n'
        f'    *"ug revert"*) return {revert_rc} ;;\n'
        '    *"uv tool"*) return 0 ;;\n'
        f"{pass_through}"
        "  esac\n"
        "}\n"
        "user_has_ug_command() { return 0; }\n"
    )


def _trusted_binaries(*paths: Path) -> str:
    cases = "|".join(
        shlex.quote(str(p)) for p in (*paths, Path("/usr/bin/python3"), Path("/bin/python3"))
    )
    return f'trusted_binary() {{ case "$1" in {cases}) return 0 ;; *) return 1 ;; esac; }}'


def _fake_ug(path: Path, root: Path) -> None:
    """A ug double that records runs and completes the machine revert as root."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _executable(
        path,
        'if [ "$1" = revert ]; then\n'
        '  printf "revert\\n" >> "$HOME/.ug-revert-ran"\n'
        f'  if [ "$HOME" = {shlex.quote(str(root / "root"))} ]; then\n'
        f"    rm -f {shlex.quote(str(root / 'etc/unitygateway/agents-state.json'))}\n"
        "  fi\n"
        "fi\n"
        "exit 0\n",
    )


def _sandbox_ug(root: Path) -> tuple[Path, Path]:
    target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    _fake_ug(target, root)
    link = root / "usr/local/bin/ug"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    return target, link


@linux_only
def test_syntax_check() -> None:
    res = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


@linux_only
def test_help_describes_purge_scope() -> None:
    res = subprocess.run([str(SCRIPT), "--help"], capture_output=True, text=True)
    assert res.returncode == 0
    assert "--purge-agent-settings" in res.stdout
    assert "--remove-mdm-tools" in res.stdout


@pytest.mark.parametrize(
    "prefix,option",
    [
        ("'' '' ''", "--dry-run"),
        ("/ host alice", "--dry-run"),
        ("/ host alice", "--help"),
        ("_ _ _", "--help"),
    ],
)
@linux_only
def test_positional_runner_args_and_empty_params(
    sandbox: dict[str, object], prefix: str, option: str
) -> None:
    root = sandbox["root"]
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})
    ug_target, ug_bin = _sandbox_ug(root)
    result = _run_main(
        sandbox, args=f"{prefix} {option} --all-users", body=_trusted_binaries(ug_target)
    )
    assert result.returncode == 0, result.stderr
    if option == "--help":
        assert "Usage:" in result.stdout
    else:
        assert "[dry run]" in result.stdout
        assert "assumes machine revert clears shared policy" in result.stdout
    assert ug_bin.exists() and (root / "usr/local/unity-gateway/tools").exists()
    assert not (root / "root/.ug-revert-ran").exists()


@pytest.mark.parametrize("args", ["bob", "a b --dry-run", "a --dry-run", "alice bob carol"])
@linux_only
def test_stray_positional_arguments_are_rejected(sandbox: dict[str, object], args: str) -> None:
    root = sandbox["root"]
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(sandbox, args=args, body=_trusted_binaries(ug_target))
    assert res.returncode == 2
    assert ug_bin.exists() and not (root / "root/.ug-revert-ran").exists()


@linux_only
def test_user_rejects_option_token() -> None:
    for args in (
        ["--user", "--dry-run"],
        ["--user=--dry-run"],
        ["--user --dry-run"],
    ):
        res = subprocess.run([str(SCRIPT), *args], capture_output=True, text=True)
        assert res.returncode == 2, args


@linux_only
def test_user_equals_and_single_slot_parsing() -> None:
    res = _run_sourced(
        'parse_args / host alice "--user bob" --user=carol; printf "%s" "${users[*]}"'
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout == "bob carol"


@linux_only
def test_conflicting_user_and_all_users_rejected() -> None:
    res = subprocess.run(
        [str(SCRIPT), "--user", "alice", "--all-users"],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 2
    assert "not both" in res.stderr


@linux_only
def test_unknown_option_rejected() -> None:
    res = subprocess.run([str(SCRIPT), "--nonsense"], capture_output=True, text=True)
    assert res.returncode == 2
    assert "Unknown option" in res.stderr


@linux_only
def test_non_root_rejected() -> None:
    if os.geteuid() == 0:
        pytest.skip("running as root")
    res = subprocess.run([str(SCRIPT), "--dry-run"], capture_output=True, text=True)
    assert res.returncode == 1
    assert "root" in res.stderr


@linux_only
def test_strip_rc_block_valid_dry_run_and_malformed(tmp_path: Path) -> None:
    rc = tmp_path / "bash.bashrc"
    original = (
        "# before\n"
        "# BEGIN unity-gateway (managed by MDM)\n"
        "alias claude='UG_SKIP_OS_SETTINGS=1 ug claude'\n"
        "# END unity-gateway\n"
        "# after\n"
    )
    rc.write_text(original)

    dry = _run_sourced(f"dry_run=1; strip_rc_block {shlex.quote(str(rc))}")
    assert dry.returncode == 0
    assert "[dry run] Strip unity-gateway block" in dry.stdout
    assert rc.read_text() == original

    live = _run_sourced(f"dry_run=0; strip_rc_block {shlex.quote(str(rc))}")
    assert live.returncode == 0
    assert rc.read_text() == "# before\n# after\n"

    for name, bad in [
        ("unclosed", "# a\n# BEGIN unity-gateway\nalias claude=x\n"),
        ("unmatched", "# a\n# END unity-gateway\n"),
        ("nested", "# BEGIN unity-gateway\n# BEGIN unity-gateway\n# END unity-gateway\n"),
    ]:
        bad_rc = tmp_path / name
        bad_rc.write_text(bad)
        res = _run_sourced(
            f"dry_run=0; strip_rc_block {shlex.quote(str(bad_rc))}; echo failures=$failures"
        )
        assert res.returncode == 0
        assert "Malformed unity-gateway markers" in res.stderr
        assert "failures=1" in res.stdout
        assert bad_rc.read_text() == bad

    # Symlinked and non-regular rc files are left untouched and fail closed.
    real_rc = tmp_path / "real-zshrc"
    real_rc.write_text("# BEGIN unity-gateway\nx\n# END unity-gateway\n")
    linked_rc = tmp_path / "linked-zshrc"
    linked_rc.symlink_to(real_rc)
    dir_rc = tmp_path / "rcdir"
    dir_rc.mkdir()
    res = _run_sourced(
        f"dry_run=0; strip_rc_block {shlex.quote(str(linked_rc))}; "
        f"strip_rc_block {shlex.quote(str(dir_rc))}; echo failures=$failures"
    )
    assert res.returncode == 0
    assert "failures=2" in res.stdout
    assert real_rc.read_text().startswith("# BEGIN unity-gateway")


@linux_only
def test_resolve_user_home_handles_spaces(tmp_path: Path) -> None:
    mocks = tmp_path / "mocks"
    mocks.mkdir()
    users_file = tmp_path / "users"
    users_file.write_text("jane:x:502:502::/home/Jane Doe:/bin/bash\n")
    _executable(
        mocks / "getent",
        'awk -F: -v u="$2" \'$1 == u\' "$UG_USERS_FILE"\n',
    )
    res = _run_sourced(
        f'PATH={shlex.quote(str(mocks))}:$PATH; printf "[%s]" "$(resolve_user_home jane)"',
        extra_env={"UG_USERS_FILE": str(users_file)},
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout == "[/home/Jane Doe]"


@linux_only
def test_list_local_users_filters_local_passwd_and_configured_uid_min(
    sandbox: dict[str, object],
) -> None:
    root = sandbox["root"]
    homes = [root / "home" / name for name in ("below", "at_limit", "default_limit")]
    for home in homes:
        home.mkdir(parents=True)
    _set_users(
        sandbox,
        [
            ("below", 1099, str(homes[0])),
            ("at_limit", 1100, str(homes[1])),
            ("default_limit", 1000, str(homes[2])),
        ],
    )
    login_defs = root / "etc/login.defs"
    login_defs.write_text("UID_MIN 1100\n")

    configured = _run_sandbox_sourced(
        sandbox, 'printf "uid_min=%s\\n" "$(read_uid_min)"; list_local_users'
    )
    assert configured.returncode == 0, configured.stderr
    assert configured.stdout.splitlines() == ["uid_min=1100", "at_limit"]
    assert "passwd" in sandbox["getent_log"].read_text().splitlines()  # type: ignore[attr-defined]

    _install_id(sandbox["mocks"], {"below": 1099})  # type: ignore[arg-type]
    rejected = _run_main(
        sandbox,
        args="--user below",
        body="trusted_binary() { return 1; }",
    )
    assert rejected.returncode == 1
    assert "Cannot resolve a safe home" in rejected.stderr

    login_defs.unlink()
    sandbox["getent_log"].unlink(missing_ok=True)  # type: ignore[attr-defined]
    default = _run_sandbox_sourced(
        sandbox, 'printf "uid_min=%s\\n" "$(read_uid_min)"; list_local_users'
    )
    assert default.returncode == 0, default.stderr
    assert default.stdout.splitlines() == ["uid_min=1000", "below", "at_limit", "default_limit"]
    assert "passwd" in sandbox["getent_log"].read_text().splitlines()  # type: ignore[attr-defined]


@pytest.mark.parametrize("getent_status", [0, 2])
@linux_only
def test_user_enumeration_falls_back_to_passwd(
    sandbox: dict[str, object], getent_status: int
) -> None:
    root = sandbox["root"]
    _set_users(sandbox, [("alice", 1500, str(root / "home/alice"))])
    _executable(sandbox["mocks"] / "getent", f"exit {getent_status}\n")
    result = _run_sandbox_sourced(sandbox, "list_local_users")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["alice"]


@linux_only
def test_trusted_directory_and_trusted_binary(tmp_path: Path) -> None:
    mocks = tmp_path / "mocks"
    mocks.mkdir()
    target = tmp_path / "bin/ug"
    target.parent.mkdir()
    _executable(target, "exit 0\n")

    # Root-owned 755 passes for both the directory and the binary.
    _executable(mocks / "stat", "printf '0 755\\n'\n")
    ok = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH; "
        f"trusted_directory {shlex.quote(str(target.parent))} && "
        f"trusted_binary {shlex.quote(str(target))}"
    )
    assert ok.returncode == 0

    # Reach the executable's own ownership and mode checks, with safe ancestors.
    for owner, mode in ((0, "775"), (0, "757"), (1000, "755")):
        _executable(
            mocks / "stat",
            f'if [ "$3" = {shlex.quote(str(target))} ]; then printf "{owner} {mode}\\n"; '
            "else printf '0 755\\n'; fi\n",
        )
        result = _run_sourced(
            f"PATH={shlex.quote(str(mocks))}:$PATH; trusted_binary {shlex.quote(str(target))}"
        )
        assert result.returncode != 0, (owner, mode)

    # A root:staff 2775 /usr/local remains untrusted even if NSS omits members.
    for mode, accepted in (("755", True), ("2775", False), ("775", False), ("777", False)):
        _executable(
            mocks / "stat",
            f'if [ "$3" = /usr/local ]; then printf "0 {mode}\\n"; else printf "0 755\\n"; fi\n',
        )
        result = _run_sourced(f"PATH={shlex.quote(str(mocks))}:$PATH; trusted_directory /usr/local")
        assert (result.returncode == 0) is accepted

    # Writable unresolved intermediate symlink ancestor is rejected even if the
    # resolved target directory is 755.
    writable_dir = tmp_path / "writable"
    writable_dir.mkdir()
    link_dir = writable_dir / "link_to_bin"
    link_dir.symlink_to(target.parent)
    _executable(
        mocks / "stat",
        f'if [ "$3" = {shlex.quote(str(writable_dir))} ]; then printf "0 777\\n"; '
        "else printf '0 755\\n'; fi\n",
    )
    bad_ancestor = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH; trusted_binary {shlex.quote(str(link_dir / 'ug'))}"
    )
    assert bad_ancestor.returncode != 0

    # A root-owned symlink chain resolves to its target and validates it.
    real_bin = tmp_path / "realbin/ug"
    real_bin.parent.mkdir()
    _executable(real_bin, "exit 0\n")
    link_root = tmp_path / "linkdir"
    link_root.mkdir()
    (link_root / "ug").symlink_to(real_bin)
    _executable(mocks / "stat", "printf '0 755\\n'\n")
    chain = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH; trusted_binary {shlex.quote(str(link_root / 'ug'))}"
    )
    assert chain.returncode == 0

    # Non-executable regular files are rejected even when root-owned.
    data_file = tmp_path / "bin/data"
    data_file.write_text("data")
    _executable(mocks / "stat", "printf '0 755\\n'\n")
    not_exec = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH; trusted_binary {shlex.quote(str(data_file))}"
    )
    assert not_exec.returncode != 0


@linux_only
def test_resolve_runuser_from_supported_system_paths(tmp_path: Path) -> None:
    for relative_path in ("sbin", "usr/sbin"):
        bin_dir = tmp_path / relative_path
        bin_dir.mkdir(parents=True)
        binary = bin_dir / "runuser"
        _executable(binary, "exit 0\n")
        res = _run_sourced(
            f"PATH={shlex.quote(str(bin_dir))}; trusted_runuser_binary() {{ return 0; }}; resolve_runuser"
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout == str(binary)


@linux_only
def test_resolve_runuser_fails_with_actionable_error(tmp_path: Path) -> None:
    empty_path = tmp_path / "empty"
    empty_path.mkdir()
    res = _run_sourced(
        f"PATH={shlex.quote(str(empty_path))}; trusted_runuser_binary() {{ return 0; }}; "
        'resolve_runuser || echo "failures=$failures"'
    )
    assert res.returncode == 0
    assert "install util-linux" in res.stderr
    assert "failures=1" in res.stdout


@linux_only
def test_remove_blocks_linked_parent_and_records_failure_on_rm_error(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    target = real_dir / "keep.txt"
    target.write_text("keep")
    link_dir = tmp_path / "linked"
    link_dir.symlink_to(real_dir)

    res = _run_sourced(
        f"linked_parent {shlex.quote(str(link_dir / 'keep.txt'))} && echo linked; "
        f"linked_parent {shlex.quote(str(target))} || echo plain; "
        f"remove {shlex.quote(str(link_dir / 'keep.txt'))}; echo failures=$failures"
    )
    assert res.returncode == 0
    assert "linked parent" in res.stderr
    assert res.stdout == "linked\nplain\nfailures=1\n"
    assert target.exists()

    # Failure in rm must record failure and continue instead of aborting under set -e.
    fail_file = tmp_path / "busy.txt"
    fail_file.write_text("busy")
    mocks = tmp_path / "mocks"
    mocks.mkdir()
    _executable(mocks / "rm", "exit 1\n")
    res2 = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH\n"
        f"remove {shlex.quote(str(fail_file))}\n"
        'echo "continued failures=$failures"\n'
    )
    assert res2.returncode == 0
    assert "Could not remove" in res2.stderr
    assert "continued failures=1" in res2.stdout


@linux_only
def test_policy_file_has_ug_ref_patterns(tmp_path: Path) -> None:
    announcement = tmp_path / "requirements.toml"
    announcement.write_text('motd = "See unity-gateway docs"\n')
    assert _run_sourced(f"policy_file_has_ug_ref {shlex.quote(str(announcement))}").returncode != 0
    ugrep_policy = tmp_path / "ugrep.toml"
    ugrep_policy.write_text('helper = "/usr/local/bin/ugrep"\n')
    assert _run_sourced(f"policy_file_has_ug_ref {shlex.quote(str(ugrep_policy))}").returncode != 0
    local_ug_policy = tmp_path / "local-ug.toml"
    local_ug_policy.write_text('command = "/usr/local/bin/ug auth-token"\n')
    assert (
        _run_sourced(f"policy_file_has_ug_ref {shlex.quote(str(local_ug_policy))}").returncode == 0
    )
    for command, expected in (
        ("/root/.local/bin/ug", True),
        ("/root/.local/bin/ucode", True),
        ("/usr/local/bin/ug", True),
        ("/usr/local/bin/ucode", True),
        ("/usr/local/unity-gateway/tools/unity-gateway/bin/ug", True),
        ("/root/.local/bin/ugrep", False),
        ("/root/.local/bin/ucodex", False),
        ("/root/Xlocal/bin/ug", False),
    ):
        policy = tmp_path / "split-auth.toml"
        policy.write_text(
            f'[model_providers.Databricks.auth]\ncommand = "{command}"\nargs = ["auth-token"]\n'
        )
        assert (
            _run_sourced(f"policy_file_has_ug_ref {shlex.quote(str(policy))}").returncode == 0
        ) is expected
    for content, expected in (
        ('command = "ug pip install foo"', False),
        ('command = "ucode pip install foo"', False),
        ('command = "/root/.local/bin/ucode auth-token"', True),
        ('command = "ucode auth-token"', True),
        (json.dumps({"command": ["ug", "unrelated"]}), False),
        (json.dumps({"command": ["ucode", "unrelated"]}), False),
        (json.dumps({"command": ["ug", "mcp-proxy"]}, indent=2), True),
        (json.dumps({"command": ["ucode", "mcp-proxy"]}, indent=2), True),
        ('command = "ug otel-headers --host example"', True),
        (json.dumps({"command": ["ug", "smart-router-hook"]}, indent=2), True),
        ('command = "ug claude-router-hook"', True),
        (json.dumps({"command": ["ug", "cowork-router-hook"]}), True),
        ('command = "ug otel-"', False),
        (json.dumps({"command": ["ug", "smart-router-hooked!"]}), False),
        ('command = "ug pi"', True),
    ):
        policy = tmp_path / "argv-policy"
        policy.write_text(content)
        assert (
            _run_sourced(f"policy_file_has_ug_ref {shlex.quote(str(policy))}").returncode == 0
        ) is expected
    linked_policy = tmp_path / "linked-policy.toml"
    linked_policy.symlink_to(announcement)
    assert _run_sourced(f"policy_file_has_ug_ref {shlex.quote(str(linked_policy))}").returncode != 0
    announcement.unlink()
    assert _run_sourced(f"policy_file_has_ug_ref {shlex.quote(str(linked_policy))}").returncode == 0
    for url, expected in (
        ("https://gateway.example.com/copilot", False),
        ("http://127.0.0.1:24680/copilot-seat-relay", True),
        ("http://127.0.0.1:24680/copilot-app-relay", True),
        ("http://127.0.0.1:24680/" + "A" * 43, False),
        ("http://127.0.0.1:24680/v1", False),
        ("http://127.0.0.1:24680/legacy-secret", False),
    ):
        policy = tmp_path / "copilot.json"
        policy.write_text(json.dumps({"copilotInferenceUrl": url}))
        assert (
            _run_sourced(f"policy_file_has_ug_ref {shlex.quote(str(policy))}").returncode == 0
        ) is expected


@pytest.mark.parametrize("symlink_policy", [False, True])
@pytest.mark.parametrize("url", ["https://gateway.example.com/copilot", "http://127.0.0.1:4321/v1"])
@linux_only
def test_foreign_copilot_policy_does_not_block_uninstall(
    sandbox: dict[str, object], tmp_path: Path, symlink_policy: bool, url: str
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    state = home / ".ucode"
    state.mkdir(parents=True)
    (state / "background-service.json").write_text(
        json.dumps({"listeners": {"copilot-app-relay": {"args": {"secret": "different"}}}})
    )
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    policy = root / "etc/github-copilot/managed-settings.json"
    policy.parent.mkdir(parents=True)
    contents = json.dumps({"copilotInferenceUrl": url})
    if symlink_policy:
        target = tmp_path / "admin-policy.json"
        target.write_text(contents)
        policy.symlink_to(target)
    else:
        policy.write_text(contents)
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(sandbox, args="--all-users", body=_trusted_binaries(ug_target, ug_bin))
    assert res.returncode == 0, res.stderr
    assert policy.read_text() == contents
    assert (home / ".ug-revert-ran").exists()
    assert not state.exists() and not ug_bin.exists()


@linux_only
def test_legacy_state_symlink_fails_closed(sandbox: dict[str, object], tmp_path: Path) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    state = home / ".ucode"
    state.mkdir(parents=True)
    external = tmp_path / "background-service.json"
    external.write_text("{}")
    (state / "background-service.json").symlink_to(external)
    policy = root / "etc/github-copilot/managed-settings.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(json.dumps({"copilotInferenceUrl": "http://127.0.0.1:4321/v1"}))
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(sandbox, args="--user alice", body=_trusted_binaries(ug_target, ug_bin))
    assert res.returncode == 1
    assert (state / "background-service.json").is_symlink()
    assert ug_bin.exists() and not (home / ".ug-revert-ran").exists()


@pytest.mark.parametrize(
    "state_file,key,legacy_owned,unit_exists,url_path",
    [
        ("background-service.json", "legacy_secret", True, False, "v1"),
        ("background-service.json", "legacy_secret", False, True, "v1"),
        ("login-service.json", "secret", True, True, "A" * 43),
        ("login-service.json", "secret", False, False, "A" * 43),
    ],
)
@linux_only
def test_legacy_copilot_url_compares_saved_user_secret(
    sandbox: dict[str, object],
    state_file: str,
    key: str,
    legacy_owned: bool,
    unit_exists: bool,
    url_path: str,
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    state = home / ".ucode"
    state.mkdir(parents=True)
    (state / state_file).write_text(
        json.dumps(
            {
                "listeners": {
                    "copilot-app-relay": {"args": {key: url_path if legacy_owned else "other"}}
                }
            }
        )
    )
    unit = home / ".config/systemd/user/ug-background.service"
    if unit_exists:
        unit.parent.mkdir(parents=True)
        unit.write_text("# Managed by unity-gateway; do not edit.\n")
    policy = root / "etc/github-copilot/managed-settings.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(json.dumps({"copilotInferenceUrl": f"http://127.0.0.1:4321/{url_path}"}))
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(sandbox, args="--user alice", body=_trusted_binaries(ug_target, ug_bin))
    assert res.returncode == int(legacy_owned), res.stderr
    assert unit.exists() is (legacy_owned and unit_exists)
    assert state.exists() is legacy_owned
    assert ug_bin.exists() is legacy_owned
    assert (home / ".ug-revert-ran").exists() is not legacy_owned
    assert policy.exists()


@linux_only
def test_unmarked_opencode_policy_retains_runtime(sandbox: dict[str, object]) -> None:
    root = sandbox["root"]
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})
    policy = root / "etc/opencode/opencode.json"
    policy.parent.mkdir(parents=True)
    contents = json.dumps(
        {"admin": True, "mcp": {"example": {"type": "local", "command": ["ug", "mcp-proxy"]}}},
        indent=2,
    )
    policy.write_text(contents)
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(
        sandbox,
        args="--skip-revert --purge-agent-settings --all-users",
        body=_trusted_binaries(ug_target),
    )
    assert res.returncode == 1
    assert policy.read_text() == contents
    assert ug_bin.exists() and (root / "usr/local/unity-gateway/tools").exists()


@pytest.mark.parametrize("owned", [False, True])
@linux_only
def test_fallback_purge_removes_only_owned_codex_catalog(
    sandbox: dict[str, object], owned: bool
) -> None:
    root = sandbox["root"]
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})
    catalog = root / "etc/codex/ug-model-catalog.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text('{"admin": true}')
    marker = root / "etc/unitygateway/agents-state.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"agents": {"codex": {"paths": [str(catalog)] if owned else []}}}))
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(
        sandbox,
        args="--skip-revert --purge-agent-settings --all-users",
        body=_trusted_binaries(ug_target),
    )
    assert res.returncode == 0, res.stderr
    assert catalog.exists() is not owned
    if not owned:
        assert catalog.read_text() == '{"admin": true}'
    assert not ug_bin.exists()


@pytest.mark.parametrize("user_state", ["matching-config", "fifo"])
@linux_only
def test_user_background_service_state_never_controls_device_copilot_policy(
    sandbox: dict[str, object], user_state: str
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    config_dir = home / ".ucode"
    config_dir.mkdir(parents=True)
    config = config_dir / "background-service.json"
    url = "http://127.0.0.1:24680/copilot-seat-relay"
    if user_state == "fifo":
        os.mkfifo(config)
    else:
        config.write_text('{"port": 24680, "listeners": {"copilot-seat-relay": {"args": {}}}}')
    policy_dir = root / "etc/github-copilot"
    policy_dir.mkdir(parents=True)
    policy = policy_dir / "managed-settings.json"
    original = json.dumps({"copilotInferenceUrl": url, "adminSetting": True})
    policy.write_text(original)
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})  # type: ignore[arg-type]
    ug_target, _ = _sandbox_ug(root)

    res = _run_main(
        sandbox,
        args="--skip-revert --user alice",
        body=_trusted_binaries(ug_target),
        timeout=5,
    )
    assert policy.read_text() == original
    assert config.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()
    assert "background-service.json" not in res.stderr
    assert res.returncode == 1


@linux_only
def test_python_json_helpers_ignore_cwd_json_live_and_dry_run(
    sandbox: dict[str, object], tmp_path: Path
) -> None:
    imported = tmp_path / "json-imported"
    (tmp_path / "json.py").write_text(
        f"from pathlib import Path; Path({str(imported)!r}).touch()\n"
    )
    marker = tmp_path / "agents-state.json"
    published = "/etc/claude-code/managed-settings.json"
    marker.write_text(json.dumps({"agents": {"claude": {"paths": [published]}}}))

    live = _run_sourced(
        f"trusted_published_marker() {{ return 0; }}; extract_published_paths {shlex.quote(str(marker))}",
        cwd=tmp_path,
    )
    assert live.returncode == 0, live.stderr
    assert live.stdout.strip() == published
    assert not imported.exists()

    root = sandbox["root"]
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})  # type: ignore[arg-type]
    state_dir = root / "etc/unitygateway"
    state_dir.mkdir()
    (state_dir / "agents-state.json").write_text(
        json.dumps({"agents": {"claude": {"paths": [str(root / published.lstrip("/"))]}}})
    )
    policy = root / published.lstrip("/")
    policy.parent.mkdir(parents=True)
    policy.write_text('{"apiKeyHelper": "/usr/local/bin/ug auth-token"}')

    dry_run = _run_main(
        sandbox,
        args="--dry-run --purge-agent-settings --skip-revert --all-users",
        cwd=tmp_path,
    )
    assert dry_run.returncode == 0, dry_run.stderr
    assert f"[dry run] rm -rf -- {shlex.quote(str(policy))}" in dry_run.stdout
    assert not imported.exists()


@pytest.mark.parametrize(
    "owner,mode,parent_trusted,owned",
    [
        (0, "644", True, True),
        (0, "664", True, False),
        (0, "646", True, False),
        (1000, "644", True, False),
        (0, "644", False, False),
    ],
)
@linux_only
def test_published_marker_must_be_trusted_to_authorize_purge(
    tmp_path: Path, owner: int, mode: str, parent_trusted: bool, owned: bool
) -> None:
    marker = tmp_path / "agents-state.json"
    policy = tmp_path / "managed-settings.json"
    policy.write_text('{"helper": "ug auth-token", "admin": true}')
    marker.write_text(json.dumps({"agents": {"claude": {"paths": [str(policy)]}}}))
    snippet = (
        f"trusted_directory() {{ return {0 if parent_trusted else 1}; }}; "
        f"stat() {{ printf '{owner} {mode}\\n'; }}; "
        "resolve_trusted_python() { printf /usr/bin/python3; }; "
        f"paths=$(extract_published_paths {shlex.quote(str(marker))}); "
        f'if policy_file_fully_owned_by_ug {shlex.quote(str(policy))} "$paths"; then printf owned; else printf preserved; fi'
    )
    res = _run_sourced(snippet)
    assert res.returncode == 0, res.stderr
    assert res.stdout == ("owned" if owned else "preserved")
    assert policy.exists()


@linux_only
def test_untrusted_published_marker_preserves_mixed_policy(sandbox: dict[str, object]) -> None:
    root = sandbox["root"]
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})
    policy = root / "etc/claude-code/managed-settings.json"
    policy.parent.mkdir(parents=True)
    policy.write_text('{"helper": "ug auth-token", "admin": true}')
    marker = root / "etc/unitygateway/agents-state.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"agents": {"claude": {"paths": [str(policy)]}}}))
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(
        sandbox,
        args="--skip-revert --purge-agent-settings --all-users",
        body=_trusted_binaries(ug_target) + "\ntrusted_published_marker() { return 1; }",
    )
    assert res.returncode == 1
    assert policy.exists() and marker.exists() and ug_bin.exists()


@linux_only
def test_sandboxed_clean_uninstall_all_users(sandbox: dict[str, object]) -> None:
    """A clean uninstall reverts users and machine settings, strips rc files, and exits 0."""
    root = sandbox["root"]
    alice_home = root / "home/alice"
    (alice_home / ".ucode").mkdir(parents=True)
    (alice_home / ".ucode/state.json").write_text("{}")
    (alice_home / ".claude").mkdir()
    (alice_home / ".claude/ucode-settings.json").write_text("{}")
    (alice_home / ".claude.json.ug.lock").write_text("")
    (alice_home / ".claude/settings.json").write_text("user-authored")
    (alice_home / ".codex").mkdir()
    (alice_home / ".codex/ucode.config.toml").write_text("ug")
    (alice_home / ".codex/config.toml").write_text("user")
    units_dir = alice_home / ".config/systemd/user"
    units_dir.mkdir(parents=True)
    (units_dir / "ug-background.service").write_text(
        "# Managed by unity-gateway; do not edit.\n[Unit]\n"
    )
    bob_home = root / "home/bob"
    bob_home.mkdir()
    _set_users(sandbox, [("alice", 502, str(alice_home)), ("bob", 503, str(bob_home))])
    _install_id(sandbox["mocks"], {"alice": 502, "bob": 503})  # type: ignore[arg-type]

    for rc_rel in ("etc/bash.bashrc", "etc/bashrc", "etc/zsh/zshrc", "etc/zshrc"):
        rc = root / rc_rel
        rc.parent.mkdir(parents=True, exist_ok=True)
        rc.write_text(
            "# existing\n# BEGIN unity-gateway (managed by MDM)\nalias claude=x\n"
            "# END unity-gateway\n# tail\n"
        )
    shared_claude = root / "etc/claude-code"
    shared_claude.mkdir(parents=True)
    (shared_claude / "managed-settings.json").write_text('{"admin": true}')
    (root / "etc/codex").mkdir(parents=True)
    (root / "etc/codex/requirements.toml").write_text("admin = true\n")
    (root / "etc/codex/ug-model-catalog.json").write_text('{"other": true}')
    etc_ug = root / "etc/unitygateway"
    etc_ug.mkdir(parents=True)
    (etc_ug / "agents-state.json").write_text("{}")
    (etc_ug / "managed-settings.json").write_text("{}")
    (root / "root/.ucode").mkdir(parents=True)
    (shared_claude / "ucode-plugins").mkdir()
    ug_target, ug_bin = _sandbox_ug(root)

    res = _run_main(
        sandbox,
        args="--all-users",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(),
    )
    assert res.returncode == 0, res.stderr
    # Per-user UG state, sidecars, and systemd units are gone; user-authored settings stay.
    assert not (alice_home / ".ucode").exists()
    assert not (alice_home / ".claude/ucode-settings.json").exists()
    assert not (alice_home / ".claude.json.ug.lock").exists()
    assert not (alice_home / ".codex/ucode.config.toml").exists()
    assert not (units_dir / "ug-background.service").exists()
    assert (alice_home / ".claude/settings.json").exists()
    assert (alice_home / ".codex/config.toml").exists()
    assert bob_home.exists()
    # Machine revert ran: agents-state.json gone, /root/.ucode and plugins cleaned.
    assert not (etc_ug / "agents-state.json").exists()
    assert not (root / "root/.ucode").exists()
    assert not (shared_claude / "ucode-plugins").exists()
    assert (root / "root/.ug-revert-ran").exists()
    # Foreign shared policy and the foreign catalog are preserved.
    assert (shared_claude / "managed-settings.json").exists()
    assert (root / "etc/codex/requirements.toml").exists()
    assert (root / "etc/codex/ug-model-catalog.json").exists()
    # rc files: the managed alias blocks are stripped, surrounding lines kept.
    for rc_rel in ("etc/bash.bashrc", "etc/bashrc", "etc/zsh/zshrc", "etc/zshrc"):
        assert (root / rc_rel).read_text() == "# existing\n# tail\n"
    # The MDM runtime and its links are removed.
    assert not ug_bin.exists()
    assert not (root / "usr/local/unity-gateway/tools").exists()


@pytest.mark.parametrize(
    "unsafe_rc", ["malformed", "symlink", "directory", "linked-parent", "sed-failure"]
)
@linux_only
def test_rc_cleanup_failure_retains_ug_runtime(
    sandbox: dict[str, object], tmp_path: Path, unsafe_rc: str
) -> None:
    root = sandbox["root"]
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})  # type: ignore[arg-type]
    rc = root / "etc/bash.bashrc"
    rc.parent.mkdir(parents=True, exist_ok=True)
    if unsafe_rc == "malformed":
        rc.write_text("# BEGIN unity-gateway\nalias ug=x\n")
    elif unsafe_rc == "symlink":
        target = tmp_path / "real-rc"
        target.write_text("# BEGIN unity-gateway\nx\n# END unity-gateway\n")
        rc.symlink_to(target)
    elif unsafe_rc == "directory":
        rc.mkdir()
    elif unsafe_rc == "linked-parent":
        rc.unlink(missing_ok=True)
        real_etc = tmp_path / "real-etc"
        real_etc.mkdir()
        (root / "etc/zsh").symlink_to(real_etc)
        rc = root / "etc/zsh/zshrc"
        (real_etc / "zshrc").write_text("# BEGIN unity-gateway\nx\n# END unity-gateway\n")
    else:
        rc.write_text("# BEGIN unity-gateway\nx\n# END unity-gateway\n")
        _executable(sandbox["mocks"] / "sed", "exit 1\n")  # type: ignore[operator]

    ug_target, ug_bin = _sandbox_ug(root)

    res = _run_main(
        sandbox,
        args="--all-users",
        body=_trusted_binaries(ug_target),
    )
    assert res.returncode == 1
    assert "Keeping ug runtime" in res.stderr
    assert ug_bin.is_symlink() and ug_bin.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()
    if unsafe_rc in {"malformed", "symlink", "directory", "linked-parent"}:
        assert "Malformed unity-gateway markers" in res.stderr or "unsafe rc file" in res.stderr
    else:
        assert "Could not update" in res.stderr


@linux_only
def test_sandboxed_user_revert_failure_keeps_recovery_state_and_runtime(
    sandbox: dict[str, object],
) -> None:
    """One user failing ug revert keeps their ~/.ucode and the ug runtime, and exits nonzero."""
    root = sandbox["root"]
    alice_home = root / "home/alice"
    (alice_home / ".ucode").mkdir(parents=True)
    (alice_home / ".ucode/state.json").write_text("{}")
    (alice_home / ".codex").mkdir(parents=True)
    (alice_home / ".codex/ucode.config.toml").write_text("ug")
    (alice_home / ".codex/config.toml").write_text("user")
    _set_users(sandbox, [("alice", 502, str(alice_home))])
    _install_id(sandbox["mocks"], {"alice": 502})  # type: ignore[arg-type]

    shared_claude = root / "etc/claude-code"
    shared_claude.mkdir(parents=True)
    (shared_claude / "managed-settings.json").write_text('{"admin": true}')
    (shared_claude / "ucode-plugins").mkdir()
    etc_ug = root / "etc/unitygateway"
    etc_ug.mkdir(parents=True)
    (etc_ug / "agents-state.json").write_text("{}")
    (etc_ug / "managed-settings.json").write_text("{}")
    (root / "root/.ucode").mkdir(parents=True)
    (root / "etc/codex").mkdir(parents=True)
    (root / "etc/codex/requirements.toml").write_text("admin = true\n")
    ug_target, ug_bin = _sandbox_ug(root)

    res = _run_main(
        sandbox,
        args="--user alice",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(revert_rc=1),
    )
    assert res.returncode == 1
    # Alice's ~/.ucode, sidecars, and the ug symlink + tools runtime are kept so she can retry.
    assert (alice_home / ".ucode/state.json").exists()
    assert (alice_home / ".codex/ucode.config.toml").exists()
    assert (alice_home / ".codex/config.toml").exists()
    assert ug_bin.is_symlink() and ug_bin.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()
    # Machine revert succeeded, so shared admin policy was not touched and /root/.ucode cleaned.
    assert (shared_claude / "managed-settings.json").exists()
    assert (root / "etc/codex/requirements.toml").exists()
    assert not (root / "root/.ucode").exists()
    assert not (etc_ug / "agents-state.json").exists()


@linux_only
def test_failed_user_file_sweep_skips_uv_uninstall_and_retains_runtime(
    sandbox: dict[str, object], tmp_path: Path
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    (home / ".ucode/state.json").write_text("{}")
    user_bin = home / ".local/bin"
    user_bin.mkdir(parents=True)
    rm_log = tmp_path / "rm.log"
    uv_log = tmp_path / "uv.log"
    _executable(sandbox["mocks"] / "code", "exit 0\n")  # type: ignore[operator]
    _executable(
        user_bin / "rm",
        f"""printf '%s\\n' "$*" >> {shlex.quote(str(rm_log))}
exit 1
""",
    )
    _executable(
        user_bin / "uv",
        f"""printf '%s\\n' "$*" >> {shlex.quote(str(uv_log))}
exit 0
""",
    )
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})  # type: ignore[arg-type]
    ug_target, ug_bin = _sandbox_ug(root)

    res = _run_main(sandbox, args="--user alice", body=_trusted_binaries(ug_target))
    assert res.returncode == 1
    assert "Could not remove all user files" in res.stderr
    assert (home / ".ucode/state.json").exists()
    assert rm_log.exists()
    assert not uv_log.exists()
    assert ug_bin.is_symlink() and ug_bin.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()


@linux_only
def test_sandboxed_machine_fallback_preserves_shared_policy_and_runtime(
    sandbox: dict[str, object],
) -> None:
    """When machine revert cannot run, fallback keeps shared policy, agents-state.json, runtime."""
    root = sandbox["root"]
    shared_claude = root / "etc/claude-code"
    shared_claude.mkdir(parents=True)
    (shared_claude / "managed-settings.json").write_text('{"admin": true}')
    (shared_claude / "ucode-plugins").mkdir()
    etc_ug = root / "etc/unitygateway"
    etc_ug.mkdir(parents=True)
    (etc_ug / "agents-state.json").write_text('{"version": 1}')
    (etc_ug / "managed-settings.json").write_text("{}")
    (root / "root/.ucode").mkdir(parents=True)
    (root / "root/.ucode/state.json").write_text("{}")
    (root / "etc/codex").mkdir(parents=True)
    (root / "etc/codex/requirements.toml").write_text("admin = true\n")
    (root / "etc/codex/ug-model-catalog.json").write_text("{}")
    (root / "usr/local/unity-gateway/tools").mkdir(parents=True)
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    _executable(ug_bin, "exit 1\n")
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})  # type: ignore[arg-type]

    res = _run_main(sandbox, args="", body="trusted_binary() { return 1; }")
    assert res.returncode == 1
    # Shared policy files, their dependencies, recovery state, and ug runtime are preserved.
    assert (shared_claude / "managed-settings.json").exists()
    assert (shared_claude / "ucode-plugins").exists()
    assert (root / "etc/codex/requirements.toml").exists()
    assert (root / "etc/codex/ug-model-catalog.json").exists()
    assert (etc_ug / "managed-settings.json").exists()
    assert (etc_ug / "agents-state.json").exists()
    assert (root / "root/.ucode/state.json").exists()
    assert ug_bin.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()
    assert "No trusted machine ug found" in res.stderr


@linux_only
def test_sandboxed_dry_run_and_purge_vscode_order(
    sandbox: dict[str, object], tmp_path: Path
) -> None:
    """Dry-run modifies nothing; purge invokes the code CLI before deleting extension dirs."""
    root = sandbox["root"]
    mocks = sandbox["mocks"]
    alice_home = root / "home/alice"
    ext_dir = alice_home / ".vscode/extensions/databricks.unity-gateway-1.0.0"
    ext_dir.mkdir(parents=True)
    (alice_home / ".ucode").mkdir(parents=True)
    (alice_home / ".codex").mkdir(parents=True)
    (alice_home / ".codex/config.toml").write_text("user")
    units_dir = alice_home / ".config/systemd/user"
    units_dir.mkdir(parents=True)
    (units_dir / "ug-background.service").write_text(
        "# Managed by unity-gateway; do not edit.\n[Unit]\n"
    )
    _set_users(sandbox, [("alice", 502, str(alice_home))])
    _install_id(sandbox["mocks"], {"alice": 502})  # type: ignore[arg-type]

    shared_claude = root / "etc/claude-code"
    shared_claude.mkdir(parents=True)
    managed_claude = shared_claude / "managed-settings.json"
    managed_claude.write_text(
        '{"apiKeyHelper": "/usr/local/bin/ug", "extraKnownMarketplaces": {"ucode-plugins": {}}}'
    )
    etc_ug = root / "etc/unitygateway"
    etc_ug.mkdir(parents=True)
    (etc_ug / "agents-state.json").write_text(
        f'{{"version": 1, "agents": {{"claude": {{"paths": ["{managed_claude}"]}}}}}}'
    )
    (root / "etc/codex").mkdir(parents=True)
    generated_codex = root / "etc/codex/config.toml"
    generated_codex.write_text("# Generated by Unity Gateway\nmodel = 'x'\n")
    non_ug_codex = root / "etc/codex/requirements.toml"
    non_ug_codex.write_text('helper = "/usr/local/bin/ugrep"\nadmin_only = true\n')
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    _executable(ug_bin, "exit 0\n")
    marker = tmp_path / "code_saw_ext"
    _executable(
        mocks / "code",
        f"if [ -d {shlex.quote(str(ext_dir))} ]; then touch {shlex.quote(str(marker))}; fi\nexit 0\n",
    )

    dry = _run_main(
        sandbox,
        args="--dry-run --purge-agent-settings --user alice",
        # Keep user_command real so dry-run gating in run() keeps every user command a preview.
        body=_trusted_binaries(ug_bin),
    )
    assert dry.returncode == 0, dry.stderr
    assert (alice_home / ".codex/config.toml").exists()
    assert (shared_claude / "managed-settings.json").exists()
    assert ext_dir.exists()
    assert (units_dir / "ug-background.service").exists()
    assert not marker.exists()

    # Replace ug with a symlink into the MDM prefix so purge verifies ownership and removes it.
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    _fake_ug(ug_target, root)
    ug_bin.unlink()
    ug_bin.symlink_to(ug_target)
    # Also place a non-MDM ucode binary to verify non-prefix files in /usr/local/bin are kept.
    foreign_ucode = root / "usr/local/bin/ucode"
    _executable(foreign_ucode, "exit 0\n")

    purge = _run_main(
        sandbox,
        args="--purge-agent-settings --skip-revert --user alice",
        body=_trusted_binaries() + "\n" + _stub_user_command(revert_rc=1, path=mocks),
    )
    assert purge.returncode == 0, purge.stderr
    assert marker.exists(), "code --uninstall-extension must run before extension dir sweep"
    assert not (alice_home / ".codex/config.toml").exists()
    assert not ext_dir.exists()
    assert not (units_dir / "ug-background.service").exists()
    assert not (alice_home / ".ucode").exists()
    assert not managed_claude.exists()
    assert not generated_codex.exists()
    assert non_ug_codex.exists()
    assert not ug_bin.exists()
    assert foreign_ucode.exists()


@pytest.mark.parametrize("mode", ["skip", "failed", "success"])
@pytest.mark.parametrize(
    "kind", ["manifest", "manifest-link", "state-link", "backups-link", "unreadable"]
)
@linux_only
def test_root_machine_backups_survive_purge(
    sandbox: dict[str, object], tmp_path: Path, mode: str, kind: str
) -> None:
    root = sandbox["root"]
    state = root / "root/.ucode"
    backups = state / "managed-backups"
    if kind == "state-link":
        state.symlink_to(tmp_path / "missing-state")
    else:
        state.mkdir()
        if kind == "backups-link":
            backups.symlink_to(tmp_path / "missing-backups")
        elif kind == "unreadable":
            if os.geteuid() == 0:
                pytest.skip("root can inspect chmod(0) directories")
            backups.mkdir(mode=0)
        else:
            backups.mkdir()
            manifest = backups / "manifest.json"
            if kind == "manifest-link":
                manifest.symlink_to(tmp_path / "missing-manifest")
            else:
                manifest.write_text("{}")
    marker = root / "etc/unitygateway/agents-state.json"
    marker.parent.mkdir(parents=True)
    marker.write_text("{}")
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})
    ug_target, ug_bin = _sandbox_ug(root)
    if mode == "failed":
        _executable(ug_target, "exit 1\n")
    try:
        res = _run_main(
            sandbox,
            args=("--skip-revert " if mode == "skip" else "")
            + "--purge-agent-settings --all-users",
            body=_trusted_binaries(ug_target),
        )
    finally:
        if kind == "unreadable":
            backups.chmod(0o755)
    assert res.returncode == 1
    assert state.exists() or state.is_symlink()
    assert marker.exists() is (mode != "success")
    assert ug_bin.exists() and (root / "usr/local/unity-gateway/tools").exists()
    assert "Root has machine-file backups" in res.stderr


@linux_only
def test_root_backup_probe_without_trusted_python_fails_closed() -> None:
    res = _run_sourced("resolve_trusted_python() { return 1; }; root_has_managed_backup_manifest")
    assert res.returncode == 0


@linux_only
def test_sandboxed_machine_backup_manifest_survives_failed_revert(
    sandbox: dict[str, object],
) -> None:
    """A user's machine-file backups block removal, even under --purge-agent-settings."""
    root = sandbox["root"]
    alice_home = root / "home/alice"
    backups = alice_home / ".ucode/managed-backups"
    backups.mkdir(parents=True)
    (backups / "manifest.json").write_text("{}")
    (alice_home / ".claude").mkdir()
    (alice_home / ".claude/settings.json").write_text("user-authored")
    _set_users(sandbox, [("alice", 502, str(alice_home))])
    _install_id(sandbox["mocks"], {"alice": 502})  # type: ignore[arg-type]
    ug_target, ug_bin = _sandbox_ug(root)

    res = _run_main(
        sandbox,
        args="--purge-agent-settings --user alice",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(revert_rc=1),
    )
    assert res.returncode == 1
    assert "machine-file backups" in res.stderr
    assert "run 'ug revert' interactively" in res.stderr
    # The backups and the runtime are retained so the user can restore machine files first.
    assert (backups / "manifest.json").exists()
    assert ug_bin.is_symlink() and ug_bin.exists()
    # Other user-authored settings were still purged.
    assert not (alice_home / ".claude/settings.json").exists()


@pytest.mark.parametrize("symlink_manifest", [False, True])
@linux_only
def test_manifest_is_preserved_even_after_successful_user_revert(
    sandbox: dict[str, object], tmp_path: Path, symlink_manifest: bool
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    backups = home / ".ucode/managed-backups"
    backups.mkdir(parents=True)
    manifest = backups / "manifest.json"
    if symlink_manifest:
        target = tmp_path / "manifest-target.json"
        target.write_text("{}")
        manifest.symlink_to(target)
    else:
        manifest.write_text("{}")
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})  # type: ignore[arg-type]
    ug_target, ug_bin = _sandbox_ug(root)

    res = _run_main(
        sandbox,
        args="--user alice",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(revert_rc=0),
    )
    assert res.returncode == 1
    assert "machine-file backups" in res.stderr
    assert "If admin files are already restored" in res.stderr
    assert str(manifest) in res.stderr
    assert manifest.exists() or manifest.is_symlink()
    assert (home / ".ucode").exists()
    assert ug_bin.is_symlink() and ug_bin.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()


@pytest.mark.parametrize(
    "scenario",
    [
        "absent",
        "manifest",
        "manifest-link",
        "parent-link",
        "non-directory",
        "switch-fails",
        "python-untrusted",
    ],
)
@linux_only
def test_manifest_inspection_runs_as_user_and_fails_closed(
    sandbox: dict[str, object], tmp_path: Path, scenario: str
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    state = home / ".ucode"
    state.mkdir(parents=True)
    backups = state / "managed-backups"
    if scenario == "parent-link":
        target = tmp_path / "backups"
        target.mkdir()
        backups.symlink_to(target)
    elif scenario == "non-directory":
        backups.write_text("not a directory")
    elif scenario in {"manifest", "manifest-link"}:
        backups.mkdir()
        manifest = backups / "manifest.json"
        if scenario == "manifest":
            manifest.write_text("{}")
        else:
            manifest.symlink_to(tmp_path / "missing-manifest")
    runuser = Path("/bin/false") if scenario == "switch-fails" else sandbox["mocks"] / "runuser"
    snippet = (
        f"RUNUSER_BIN={shlex.quote(str(runuser))}; "
        f"SETSID_BIN={shlex.quote(str(sandbox['mocks'] / 'setsid'))}; "
        + ("trusted_binary() { return 1; }; " if scenario == "python-untrusted" else "")
        + f"user_has_managed_backup_manifest alice {shlex.quote(str(home))}"
    )
    res = _run_sandbox_sourced(sandbox, snippet)
    assert (res.returncode == 0) is (scenario != "absent")


@pytest.mark.parametrize("late_manifest", [False, True])
@linux_only
def test_user_manifest_check_preserves_backups_hidden_from_root(
    sandbox: dict[str, object], late_manifest: bool
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    manifest = home / ".ucode/managed-backups/manifest.json"
    if late_manifest:
        override = f"user_has_managed_backup_manifest() {{ mkdir -p {shlex.quote(str(manifest.parent))}; touch {shlex.quote(str(manifest))}; return 1; }}"
    else:
        override = "user_has_managed_backup_manifest() { return 0; }"
    res = _run_main(
        sandbox,
        args="--skip-revert --purge-agent-settings --user alice",
        body=_trusted_binaries(ug_target) + "\n" + override,
    )
    assert res.returncode == 1
    assert (home / ".ucode").exists() and ug_bin.exists()
    if late_manifest:
        assert manifest.exists()


@linux_only
def test_sandboxed_sudo_user_defaults_to_invoking_user(sandbox: dict[str, object]) -> None:
    """Without --user/--all-users, SUDO_USER selects only that user's profile."""
    root = sandbox["root"]
    alice_home = root / "home/alice"
    (alice_home / ".ucode").mkdir(parents=True)
    bob_home = root / "home/bob"
    (bob_home / ".ucode").mkdir(parents=True)
    _set_users(sandbox, [("alice", 502, str(alice_home)), ("bob", 503, str(bob_home))])
    _install_id(sandbox["mocks"], {"alice": 502, "bob": 503})  # type: ignore[arg-type]
    ug_target, ug_bin = _sandbox_ug(root)

    res = _run_main(
        sandbox,
        args="",
        env={"SUDO_USER": "alice"},
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(),
    )
    assert res.returncode == 1
    assert not (alice_home / ".ucode").exists()
    assert (bob_home / ".ucode").exists()
    assert ug_bin.exists()


def _setup_state_probe_home(home: Path, tmp_path: Path, scenario: str) -> Path | None:
    if scenario == "home-missing":
        return None
    home.mkdir(parents=True)
    parent = home / ".config"
    if scenario == "state":
        (home / ".ucode").mkdir()
    elif scenario == "dangling":
        (home / ".copilot").mkdir()
        (home / ".copilot/ug-providers-test.json").symlink_to(tmp_path / "missing")
    elif scenario in {"parent-link", "state-and-unsafe-parent"}:
        if scenario == "state-and-unsafe-parent":
            (home / ".ucode").mkdir()
        parent.symlink_to(tmp_path / "missing")
    elif scenario == "parent-file":
        parent.write_text("not a directory")
    elif scenario in {"unreadable", "home-unreadable", "parent-unreadable"}:
        if os.geteuid() == 0:
            pytest.skip("root can inspect chmod(0) directories")
        if scenario == "unreadable":
            parent.mkdir(mode=0)
            return parent
        protected = home if scenario == "home-unreadable" else home.parent
        protected.chmod(0)
        return protected
    return None


@pytest.mark.parametrize(
    "probe_status,has_state", [(0, True), (42, False), (43, True), (44, True), (1, True)]
)
@linux_only
def test_root_state_fallback_is_conservative(
    tmp_path: Path, probe_status: int, has_state: bool
) -> None:
    home = tmp_path / "home"
    _setup_state_probe_home(home, tmp_path, "stateless")
    res = _run_sourced(
        "resolve_trusted_python() { printf /usr/bin/python3; }; "
        f"run_ug_state_probe() {{ return {probe_status}; }}; "
        f"user_has_ug_state {shlex.quote(str(home))}"
    )
    assert (res.returncode == 0) is has_state


@pytest.mark.parametrize(
    "relative_path,dangling",
    [
        (".claude/ucode-settings.json", False),
        (".codex/ucode.config.toml", False),
        (".copilot/ug-providers-test.json", True),
        (".gemini/ucode.env", False),
        (".config/systemd/user/ug-login.service", False),
    ],
)
@linux_only
def test_root_and_owner_state_probes_cover_same_paths(
    sandbox: dict[str, object], tmp_path: Path, relative_path: str, dangling: bool
) -> None:
    home = sandbox["root"] / "home/alice"
    state = home / relative_path
    state.parent.mkdir(parents=True)
    if dangling:
        state.symlink_to(tmp_path / "missing")
    else:
        state.write_text("state")
    snippet = (
        f"RUNUSER_BIN={shlex.quote(str(sandbox['mocks'] / 'runuser'))}; "
        f"SETSID_BIN={shlex.quote(str(sandbox['mocks'] / 'setsid'))}; "
        f"user_has_ug_state {shlex.quote(str(home))} && "
        f"user_has_ug_state_for_user alice {shlex.quote(str(home))}"
    )
    res = _run_sandbox_sourced(sandbox, snippet)
    assert res.returncode == 0, res.stderr


@linux_only
def test_root_state_probe_fails_closed_without_trusted_python(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    res = _run_sourced(
        f"resolve_trusted_python() {{ return 1; }}; user_has_ug_state {shlex.quote(str(home))}"
    )
    assert res.returncode == 0


@pytest.mark.parametrize(
    "scenario",
    [
        "stateless",
        "state",
        "dangling",
        "parent-link",
        "parent-file",
        "state-and-unsafe-parent",
        "unreadable",
        "home-unreadable",
        "parent-unreadable",
        "home-missing",
        "runner-fails",
        "python-untrusted",
    ],
)
@linux_only
def test_owner_state_inspection_fails_closed(
    sandbox: dict[str, object], tmp_path: Path, scenario: str
) -> None:
    root = sandbox["root"]
    home = root / ("home/protected/alice" if scenario == "parent-unreadable" else "home/alice")
    restore = _setup_state_probe_home(home, tmp_path, scenario)
    runuser = Path("/bin/false") if scenario == "runner-fails" else sandbox["mocks"] / "runuser"
    snippet = (
        f"RUNUSER_BIN={shlex.quote(str(runuser))}; "
        f"SETSID_BIN={shlex.quote(str(sandbox['mocks'] / 'setsid'))}; "
        + ("trusted_binary() { return 1; }; " if scenario == "python-untrusted" else "")
        + "UG_USER_STATE_UNCERTAIN=1; UG_USER_HOME_ABSENT=1; "
        + f"if user_has_ug_state_for_user alice {shlex.quote(str(home))}; then state=1; else state=0; fi; "
        + 'printf "state=%s uncertain=%s absent=%s\\n" "$state" "$UG_USER_STATE_UNCERTAIN" "$UG_USER_HOME_ABSENT"'
    )
    try:
        res = _run_sandbox_sourced(sandbox, snippet)
    finally:
        if restore is not None:
            restore.chmod(0o755)
    assert res.returncode == 0, res.stderr
    expected_state = int(scenario not in {"stateless", "home-missing"})
    expected_uncertain = int(scenario not in {"stateless", "state", "dangling", "home-missing"})
    expected_absent = int(scenario == "home-missing")
    assert (
        res.stdout
        == f"state={expected_state} uncertain={expected_uncertain} absent={expected_absent}\n"
    )


@linux_only
def test_stateless_account_skips_revert(sandbox: dict[str, object]) -> None:
    root = sandbox["root"]
    alice_home = root / "home/alice"
    (alice_home / ".ucode").mkdir(parents=True)
    bob_home = root / "home/bob"
    bob_home.mkdir()
    _set_users(sandbox, [("alice", 502, str(alice_home)), ("bob", 503, str(bob_home))])
    _install_id(sandbox["mocks"], {"alice": 502, "bob": 503})
    ug_target, ug_bin = _sandbox_ug(root)

    body = _trusted_binaries(ug_target, ug_bin) + "\nuser_has_ug_state() { return 1; }"
    res = _run_main(sandbox, args="--all-users", body=body)
    assert res.returncode == 0, res.stderr
    assert (alice_home / ".ug-revert-ran").exists()
    assert not (bob_home / ".ug-revert-ran").exists()
    assert not (alice_home / ".ucode").exists()
    assert not ug_bin.exists()


@pytest.mark.parametrize("purge", [False, True])
@linux_only
def test_failed_owner_state_inspection_preserves_user_and_runtime(
    sandbox: dict[str, object], purge: bool
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    body = (
        _trusted_binaries(ug_target, ug_bin)
        + "\nuser_has_ug_state_for_user() { UG_USER_STATE_UNCERTAIN=1; return 0; }"
    )
    res = _run_main(
        sandbox, args=("--purge-agent-settings " if purge else "") + "--user alice", body=body
    )
    assert res.returncode == 1
    assert (home / ".ug-revert-ran").exists()
    assert (home / ".ucode").exists() and ug_bin.exists()


@linux_only
def test_sandboxed_revert_exit_zero_with_remaining_agents_state_retains_runtime(
    sandbox: dict[str, object],
) -> None:
    """If ug revert exits 0 without removing agents-state.json, retain state and runtime."""
    root = sandbox["root"]
    etc_ug = root / "etc/unitygateway"
    etc_ug.mkdir(parents=True)
    (etc_ug / "agents-state.json").write_text('{"version": 1}')
    shared_claude = root / "etc/claude-code"
    shared_claude.mkdir(parents=True)
    foreign_note = shared_claude / "admin-note.txt"
    foreign_note.write_text("keep me")
    # ug exits 0 but leaves agents-state.json behind.
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    ug_target.parent.mkdir(parents=True)
    _executable(ug_target, "exit 0\n")
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})  # type: ignore[arg-type]

    res = _run_main(
        sandbox,
        args="",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(),
    )
    assert res.returncode == 1
    assert (etc_ug / "agents-state.json").exists()
    assert ug_bin.exists()
    assert foreign_note.exists()
    assert "still remain" in res.stderr

    # After removing agents-state.json and ug, a second default run exits 0.
    (etc_ug / "agents-state.json").unlink()
    ug_bin.unlink()
    shutil.rmtree(root / "usr/local/unity-gateway/tools")
    rerun = _run_main(sandbox, args="", body=_trusted_binaries() + "\n" + _stub_user_command())
    assert rerun.returncode == 0, rerun.stderr
    assert foreign_note.exists()


@linux_only
def test_sandboxed_explicit_unknown_user_fails(sandbox: dict[str, object]) -> None:
    """Explicitly passing an unresolvable --user exits nonzero."""
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})  # type: ignore[arg-type]
    res = _run_main(sandbox, args="--user nonexistent", body="trusted_binary() { return 1; }")
    assert res.returncode == 1
    assert "Cannot resolve a safe home for nonexistent" in res.stderr


@pytest.mark.parametrize(
    "refusal", ["symlink", "symlink-trailing", "linked-parent", "non-directory"]
)
@pytest.mark.parametrize("selection", ["--all-users", "--user alice"])
@linux_only
def test_refused_home_retains_shared_runtime(
    sandbox: dict[str, object], refusal: str, selection: str
) -> None:
    root = sandbox["root"]
    real_home = root / "home/real/alice"
    (real_home / ".ucode").mkdir(parents=True)
    (real_home / ".ucode/state.json").write_text("{}")
    if refusal in {"symlink", "symlink-trailing"}:
        home = root / "home/alice"
        home.symlink_to(real_home)
    elif refusal == "linked-parent":
        linked_parent = root / "linked-home"
        linked_parent.symlink_to(real_home.parent)
        home = linked_parent / "alice"
    else:
        home = root / "home/not-a-directory"
        home.write_text("not a directory")
    home_entry = str(home) + ("/" if refusal == "symlink-trailing" else "")
    _set_users(sandbox, [("alice", 1500, home_entry)])
    _install_id(sandbox["mocks"], {"alice": 1500})  # type: ignore[arg-type]
    ug_target, ug_bin = _sandbox_ug(root)

    res = _run_main(
        sandbox,
        args=selection,
        body=_trusted_binaries(ug_target),
    )
    assert res.returncode == 1
    assert res.stderr.count("Cannot resolve a safe home") == 1
    assert (real_home / ".ucode/state.json").exists()
    assert ug_bin.is_symlink() and ug_bin.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()


@linux_only
def test_batch_keeps_home_beneath_dangling_parent_link(sandbox: dict[str, object]) -> None:
    root = sandbox["root"]
    link = root / "outside/linked"
    link.parent.mkdir(parents=True)
    link.symlink_to(root / "missing-target")
    _set_users(sandbox, [("alice", 1500, str(link / "alice"))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(sandbox, args="--all-users", body=_trusted_binaries(ug_target))
    assert res.returncode == 1
    assert "Cannot resolve a safe home" in res.stderr
    assert ug_bin.exists()


@pytest.mark.parametrize("trust", ["trusted", "link-owner", "link-directory", "target-directory"])
@linux_only
def test_selected_user_under_linked_home_parent(sandbox: dict[str, object], trust: str) -> None:
    root = sandbox["root"]
    target = root / "var/home"
    home = target / "alice"
    (home / ".ucode").mkdir(parents=True)
    (home / ".copilot").mkdir()
    (home / ".copilot/ug-providers-example.json").write_text("{}")
    link = root / "home"
    link.symlink_to(target)
    _set_users(sandbox, [("alice", 1500, str(link / "alice"))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    link_owner = "1500" if trust == "link-owner" else "0"
    link_dir_mode = "777" if trust == "link-directory" else "755"
    target_mode = "777" if trust == "target-directory" else "755"
    _executable(
        sandbox["mocks"] / "stat",
        f"""if [ "$2" = '%u' ]; then printf '{link_owner}\\n'
 elif [ "$3" = {shlex.quote(str(root))} ]; then printf '0 {link_dir_mode}\\n'
 elif [ "$3" = {shlex.quote(str(target))} ]; then printf '0 {target_mode}\\n'
 else printf '0 755\\n'; fi
""",
    )
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(
        sandbox,
        args="--user alice",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(),
    )
    accepted = trust == "trusted"
    assert res.returncode == (0 if accepted else 1), res.stderr
    assert (home / ".ucode").exists() is not accepted
    assert (home / ".copilot/ug-providers-example.json").exists() is not accepted
    assert ug_bin.exists() is not accepted


@linux_only
def test_sandboxed_zero_exit_revert_with_residual_policy_ref_retains_runtime(
    sandbox: dict[str, object],
) -> None:
    """Zero-exit revert that leaves a UG reference in managed-settings.json retains runtime."""
    root = sandbox["root"]
    shared_claude = root / "etc/claude-code"
    shared_claude.mkdir(parents=True)
    (shared_claude / "managed-settings.json").write_text(
        '{"extraKnownMarketplaces": {"ucode-plugins": {}}}'
    )
    (shared_claude / "ucode-plugins").mkdir()
    ug_target, ug_bin = _sandbox_ug(root)
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})  # type: ignore[arg-type]

    body = _trusted_binaries(ug_target)
    res = _run_main(sandbox, args="", body=body)
    assert res.returncode == 1
    assert ug_bin.is_symlink() and ug_bin.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()

    # Under --purge-agent-settings, a mixed policy not listed in agents-state.json that
    # still references UG retains both ucode-plugins and the runtime and exits 1.
    purge = _run_main(sandbox, args="--purge-agent-settings", body=body)
    assert purge.returncode == 1
    assert ug_bin.is_symlink() and ug_bin.exists()
    assert (shared_claude / "managed-settings.json").exists()
    assert (shared_claude / "ucode-plugins").exists()

    # Split auth commands can refer to the root user's installation without a manifest.
    (shared_claude / "managed-settings.json").unlink()
    policy = root / "etc/codex/config.toml"
    policy.parent.mkdir(parents=True)
    policy.write_text(
        '[model_providers.Databricks.auth]\ncommand = "/root/.local/bin/ug"\nargs = ["auth-token"]\n'
    )
    root_ug = root / "root/.local/bin/ug"
    root_ug.parent.mkdir(parents=True)
    _executable(root_ug, "exit 0\n")
    uv = root_ug.parent / "uv"
    uv_log = root / "root/uv.log"
    _executable(uv, f'printf "%s\\n" "$*" >> {shlex.quote(str(uv_log))}\nexit 0\n')
    assert not (root / "etc/unitygateway/agents-state.json").exists()
    split = _run_main(
        sandbox,
        args="--skip-revert --purge-agent-settings --all-users",
        body=_trusted_binaries(ug_target, root_ug, uv),
    )
    assert split.returncode == 1
    assert policy.exists() and root_ug.exists() and not uv_log.exists()
    assert ug_bin.exists() and (root / "usr/local/unity-gateway/tools").exists()

    root_ucode = root_ug.with_name("ucode")
    _executable(root_ucode, "exit 0\n")
    root_state = root / "root/.ucode"
    root_state.mkdir()
    (root_state / "state.json").write_text("{}")
    policy.write_text(
        '[model_providers.Databricks.auth]\ncommand = "/root/.local/bin/ucode"\nargs = ["auth-token"]\n'
    )
    assert not (root_state / "managed-backups/manifest.json").exists()
    legacy = _run_main(
        sandbox,
        args="--skip-revert --purge-agent-settings --all-users",
        body=_trusted_binaries(ug_target, root_ug, root_ucode, uv),
    )
    assert legacy.returncode == 1
    assert policy.exists() and root_ucode.exists() and (root_state / "state.json").exists()
    assert not uv_log.exists() and ug_bin.exists()


@linux_only
def test_sandboxed_user_switching_uses_runuser_for_user_privileges(
    sandbox: dict[str, object], tmp_path: Path
) -> None:
    """Per-user revert and cleanup run through runuser -u <user> -- env -i with the user's HOME."""
    root = sandbox["root"]
    alice_home = root / "home/alice"
    (alice_home / ".ucode").mkdir(parents=True)
    (alice_home / ".ucode/state.json").write_text("{}")
    user_bin = alice_home / ".local/bin"
    user_bin.mkdir(parents=True)
    uv_log = tmp_path / "user-uv.log"
    _executable(
        user_bin / "uv",
        f"""printf '%s\\n' "$*" >> {shlex.quote(str(uv_log))}
exit 0
""",
    )
    bob_home = root / "home/bob"
    bob_home.mkdir()
    _set_users(sandbox, [("alice", 502, str(alice_home)), ("bob", 503, str(bob_home))])
    _install_id(sandbox["mocks"], {"alice": 502, "bob": 503})  # type: ignore[arg-type]

    etc_ug = root / "etc/unitygateway"
    etc_ug.mkdir(parents=True)
    (etc_ug / "agents-state.json").write_text("{}")
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    _fake_ug(ug_target, root)
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    # Both the machine ug and the per-user ug on PATH resolve to the same fake.
    ug_bin.symlink_to(ug_target)

    res = _run_main(
        sandbox,
        args="--user alice",
        body=_trusted_binaries(ug_target, ug_bin),
    )
    assert res.returncode == 0, res.stderr
    setsid_log = sandbox["setsid_log"].read_text().splitlines()  # type: ignore[attr-defined]
    assert setsid_log[:3] == ["-w", str(sandbox["mocks"] / "runuser"), "-u"]
    assert set(sandbox["setsid_stdin_log"].read_text().splitlines()) == {"/dev/null"}
    log = sandbox["runuser_log"].read_text().splitlines()  # type: ignore[attr-defined]
    assert "-u" in log and "alice" in log and "--" in log
    assert "/usr/bin/env" in log and "-i" in log
    assert f"HOME={alice_home}" in log
    assert "USER=alice" in log and "LOGNAME=alice" in log
    assert "ug revert" in " ".join(log)
    assert f"HOME={bob_home}" in log  # Unselected Bob is inspected, not reverted.
    # Both the machine revert (HOME=/root) and alice's user revert ran; bob's did not.
    assert (root / "root/.ug-revert-ran").exists()
    assert (alice_home / ".ug-revert-ran").exists()
    assert not (bob_home / ".ug-revert-ran").exists()
    assert uv_log.read_text().splitlines() == ["tool list"]
    # Alice's UG state was removed under her own privileges, and the runtime is gone.
    assert not (alice_home / ".ucode").exists()
    assert not ug_bin.exists()


@pytest.mark.parametrize(
    "skip,purge,relay,revert_fails",
    [
        (False, False, False, False),
        (False, True, False, False),
        (True, True, False, False),
        (True, False, True, False),
        (True, True, True, False),
        (False, False, True, False),
        (False, True, True, False),
        (False, False, True, True),
        (False, True, True, True),
    ],
)
@linux_only
def test_systemd_units_disable_before_cleanup_and_remove_wants_links(
    sandbox: dict[str, object],
    tmp_path: Path,
    skip: bool,
    purge: bool,
    relay: bool,
    revert_fails: bool,
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    units = home / ".config/systemd/user"
    wants = units / "default.target.wants"
    wants.mkdir(parents=True)
    owned = ("ug-background.service", "ug-login.service")
    foreign = "ug-codex-otel.service"
    for name in (*owned, foreign):
        (units / name).write_text(
            "# Managed by unity-gateway; do not edit.\n[Unit]\n" if name in owned else "[Unit]\n"
        )
        (wants / name).symlink_to(f"../{name}")
    user_bin = home / ".local/bin"
    user_bin.mkdir(parents=True)
    systemctl_log = tmp_path / "systemctl.log"
    _executable(
        user_bin / "systemctl",
        f"""if [ "$2" = disable ]; then
  [ -f "$HOME/.config/systemd/user/$4" ] && printf '%s\\n' "$4 existed" >> {shlex.quote(str(systemctl_log))}
fi
exit 0
""",
    )
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})  # type: ignore[arg-type]
    ug_target, ug_bin = _sandbox_ug(root)
    if revert_fails:
        _executable(ug_target, "exit 1\n")
    if relay:
        policy = root / "etc/github-copilot/managed-settings.json"
        policy.parent.mkdir(parents=True)
        policy.write_text(
            json.dumps({"copilotInferenceUrl": "http://127.0.0.1:24680/copilot-seat-relay"})
        )
    res = _run_main(
        sandbox,
        args=("--skip-revert " if skip else "")
        + ("--purge-agent-settings " if purge else "")
        + "--user alice",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(path=user_bin),
    )
    if relay:
        assert res.returncode == 1, res.stderr
        assert policy.exists()
        assert not (home / ".ucode/managed-backups/manifest.json").exists()
        assert all((units / name).exists() and (wants / name).is_symlink() for name in owned)
        assert not systemctl_log.exists()
        assert (home / ".ucode").exists() and ug_bin.exists()
        assert (root / "usr/local/unity-gateway/tools").exists()
    else:
        assert res.returncode == 0, res.stderr
        assert all(
            not (units / name).exists() and not (wants / name).is_symlink() for name in owned
        )
        assert not (home / ".ucode").exists() and not ug_bin.exists()
        assert set(systemctl_log.read_text().splitlines()) == {f"{name} existed" for name in owned}
    assert (units / foreign).exists()
    assert (wants / foreign).is_symlink()


@pytest.mark.parametrize("scenario", ["unreadable", "inspection-error"])
@linux_only
def test_uninspectable_relay_unit_does_not_run_user_revert(
    sandbox: dict[str, object], scenario: str
) -> None:
    if scenario == "unreadable" and os.geteuid() == 0:
        pytest.skip("root can inspect chmod(0) directories")
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    config = home / ".config"
    if scenario == "unreadable":
        config.mkdir(mode=0)
    policy = root / "etc/github-copilot/managed-settings.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(
        json.dumps({"copilotInferenceUrl": "http://127.0.0.1:24680/copilot-seat-relay"})
    )
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    body = _trusted_binaries(ug_target, ug_bin)
    if scenario == "inspection-error":
        body += "\nuser_has_retained_relay() { return 1; }"
        body += "\nuser_has_ug_state_for_user() { UG_USER_STATE_UNCERTAIN=1; return 0; }"
    try:
        res = _run_main(sandbox, args="--user alice", body=body)
    finally:
        if scenario == "unreadable":
            config.chmod(0o755)
    assert res.returncode == 1
    assert not (home / ".ug-revert-ran").exists()
    assert (home / ".ucode").exists() and ug_bin.exists()


@pytest.mark.parametrize("purge", [False, True])
@linux_only
def test_failed_machine_revert_does_not_stop_retained_user_relay(
    sandbox: dict[str, object], purge: bool
) -> None:
    root = sandbox["root"]
    alice = root / "home/alice"
    bob = root / "home/bob"
    (alice / ".ucode").mkdir(parents=True)
    (bob / ".ucode").mkdir(parents=True)
    unit = alice / ".config/systemd/user/ug-background.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("# Managed by unity-gateway; do not edit.\n")
    policy = root / "etc/github-copilot/managed-settings.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(
        json.dumps({"copilotInferenceUrl": "http://127.0.0.1:24680/copilot-seat-relay"})
    )
    _set_users(sandbox, [("alice", 1500, str(alice)), ("bob", 1501, str(bob))])
    _install_id(sandbox["mocks"], {"alice": 1500, "bob": 1501})
    ug_target, ug_bin = _sandbox_ug(root)
    _executable(
        ug_target,
        f'if [ "$HOME" = {shlex.quote(str(root / "root"))} ]; then exit 1; fi\n'
        'touch "$HOME/.ug-revert-ran"\n',
    )
    res = _run_main(
        sandbox,
        args=("--purge-agent-settings " if purge else "") + "--all-users",
        body=_trusted_binaries(ug_target, ug_bin),
    )
    assert res.returncode == 1
    assert not (alice / ".ug-revert-ran").exists()
    assert (bob / ".ug-revert-ran").exists() and not (bob / ".ucode").exists()
    assert unit.exists() and (alice / ".ucode").exists()
    assert policy.exists() and ug_bin.exists() and (root / "usr/local/unity-gateway/tools").exists()
    assert "Run 'ug revert' as alice" in res.stderr and str(policy) in res.stderr


@pytest.mark.parametrize("scenario", ["absent", "symlink", "file", "unreadable"])
@linux_only
def test_relay_state_parent_check_fails_closed(
    sandbox: dict[str, object], tmp_path: Path, scenario: str
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    home.mkdir(parents=True)
    state = home / ".ucode"
    if scenario == "symlink":
        state.symlink_to(tmp_path / "missing")
    elif scenario == "file":
        state.write_text("not a directory")
    elif scenario == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root can inspect chmod(0) directories")
        state.mkdir(mode=0)
    snippet = (
        f"RUNUSER_BIN={shlex.quote(str(sandbox['mocks'] / 'runuser'))}; "
        f"SETSID_BIN={shlex.quote(str(sandbox['mocks'] / 'setsid'))}; "
        f"user_has_retained_relay alice {shlex.quote(str(home))}"
    )
    try:
        res = _run_sandbox_sourced(sandbox, snippet)
    finally:
        if scenario == "unreadable":
            state.chmod(0o755)
    assert (res.returncode == 0) is (scenario != "absent")


@pytest.mark.parametrize("name", ["background-service.json", "login-service.json"])
@pytest.mark.parametrize("dangling", [False, True])
@pytest.mark.parametrize("late_check", [False, True])
@linux_only
def test_retained_copilot_policy_preserves_relay_state_without_units(
    sandbox: dict[str, object], tmp_path: Path, name: str, dangling: bool, late_check: bool
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    state = home / ".ucode"
    state.mkdir(parents=True)
    config = state / name
    if dangling:
        config.symlink_to(tmp_path / "missing-config")
    else:
        config.write_text("{}")
    policy = root / "etc/github-copilot/managed-settings.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(
        json.dumps({"copilotInferenceUrl": "http://127.0.0.1:24680/copilot-seat-relay"})
    )
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    body = _trusted_binaries(ug_target) + "\n" + _stub_user_command()
    if late_check:
        body += "\nuser_has_retained_relay() { return 1; }"
    res = _run_main(sandbox, args="--skip-revert --purge-agent-settings --user alice", body=body)
    assert res.returncode == 1
    assert config.exists() or config.is_symlink()
    assert not (state / "managed-backups/manifest.json").exists()
    assert not (home / ".config/systemd/user/ug-background.service").exists()
    assert not (home / ".config/systemd/user/ug-login.service").exists()
    assert state.exists() and ug_bin.exists() and (root / "usr/local/unity-gateway/tools").exists()


@pytest.mark.parametrize("unit_name", ["ug-background.service", "ug-login.service"])
@pytest.mark.parametrize("dangling", [False, True])
@linux_only
def test_retained_copilot_policy_preserves_symlinked_relay_unit(
    sandbox: dict[str, object], unit_name: str, dangling: bool
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    unit = home / ".config/systemd/user" / unit_name
    unit.parent.mkdir(parents=True)
    target = home / "relay.service"
    if not dangling:
        target.write_text("# Managed by unity-gateway; do not edit.\n")
    unit.symlink_to(target)
    policy = root / "etc/github-copilot/managed-settings.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(
        json.dumps({"copilotInferenceUrl": "http://127.0.0.1:24680/copilot-seat-relay"})
    )
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)

    res = _run_main(
        sandbox,
        args="--skip-revert --purge-agent-settings --user alice",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(),
    )
    assert res.returncode == 1
    assert policy.exists() and unit.is_symlink() and unit.readlink() == target
    assert not (home / ".ucode/managed-backups/manifest.json").exists()
    assert (home / ".ucode").exists() and ug_bin.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()


@linux_only
def test_purge_owned_copilot_policy_cleans_relay_in_one_pass(
    sandbox: dict[str, object], tmp_path: Path
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    unit = home / ".config/systemd/user/ug-background.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("# Managed by unity-gateway; do not edit.\n")
    wants = unit.parent / "default.target.wants/ug-background.service"
    wants.parent.mkdir()
    wants.symlink_to("../ug-background.service")
    policy = root / "etc/github-copilot/managed-settings.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(
        json.dumps({"copilotInferenceUrl": "http://127.0.0.1:24680/copilot-seat-relay"})
    )
    marker = root / "etc/unitygateway/agents-state.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"agents": {"copilot": {"paths": [str(policy)]}}}))
    user_bin = home / ".local/bin"
    user_bin.mkdir(parents=True)
    systemctl_log = tmp_path / "systemctl.log"
    _executable(
        user_bin / "systemctl",
        f'if [ "$2" = disable ]; then [ -f {shlex.quote(str(marker))} ] || exit 1; '
        f'printf "%s\\n" "$4" >> {shlex.quote(str(systemctl_log))}; fi\n',
    )
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)

    res = _run_main(
        sandbox,
        args="--skip-revert --purge-agent-settings --user alice",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(path=user_bin),
    )
    assert res.returncode == 0, res.stderr
    assert systemctl_log.read_text().splitlines() == ["ug-background.service"]
    assert not policy.exists() and not marker.exists()
    assert not unit.exists() and not wants.is_symlink()
    assert not (home / ".ucode").exists() and not ug_bin.exists()
    assert not (root / "usr/local/unity-gateway/tools").exists()


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:24680/copilot-seat-relay", "http://127.0.0.1:4321/v1"]
)
@linux_only
def test_dry_run_previews_cleanup_after_machine_revert(
    sandbox: dict[str, object], url: str
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    unit = home / ".config/systemd/user/ug-background.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("# Managed by unity-gateway; do not edit.\n")
    policy = root / "etc/github-copilot/managed-settings.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(json.dumps({"copilotInferenceUrl": url}))
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(sandbox, args="--dry-run --user alice", body=_trusted_binaries(ug_target))
    assert res.returncode == 0, res.stderr
    assert "assumes machine revert clears shared policy" in res.stdout
    assert "If machine revert leaves the Copilot relay URL" in res.stdout
    assert "ug runtime and exits nonzero" in res.stdout
    assert shlex.quote(str(root / "usr/local/unity-gateway/tools")) in res.stdout
    assert unit.exists() and (home / ".ucode").exists() and ug_bin.exists() and policy.exists()


@pytest.mark.parametrize("purge", [False, True])
@linux_only
def test_skip_revert_dry_run_previews_relay_retention(
    sandbox: dict[str, object], purge: bool
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    policy = root / "etc/github-copilot/managed-settings.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(
        json.dumps({"copilotInferenceUrl": "http://127.0.0.1:24680/copilot-seat-relay"})
    )
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(
        sandbox,
        args="--dry-run --skip-revert "
        + ("--purge-agent-settings " if purge else "")
        + "--user alice",
        body=_trusted_binaries(ug_target),
    )
    assert res.returncode == int(purge), res.stderr
    assert "[dry run] Run user cleanup for alice" in res.stdout
    assert "relay_blocked=" not in res.stdout
    assert (home / ".ucode").exists() and ug_bin.exists() and policy.exists()


@linux_only
def test_dry_run_does_not_read_nonregular_copilot_policy(sandbox: dict[str, object]) -> None:
    root = sandbox["root"]
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})
    policy = root / "etc/github-copilot/managed-settings.json"
    policy.parent.mkdir(parents=True)
    os.mkfifo(policy)
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(
        sandbox, args="--dry-run --all-users", body=_trusted_binaries(ug_target), timeout=5
    )
    assert res.returncode == 0, res.stderr
    assert policy.exists() and ug_bin.exists()


@linux_only
def test_machine_revert_clearing_copilot_policy_removes_relay(sandbox: dict[str, object]) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    unit = home / ".config/systemd/user/ug-background.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("# Managed by unity-gateway; do not edit.\n")
    policy = root / "etc/github-copilot/managed-settings.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(
        json.dumps({"copilotInferenceUrl": "http://127.0.0.1:24680/copilot-seat-relay"})
    )
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    _executable(ug_target, f"rm -f -- {shlex.quote(str(policy))}\n")
    res = _run_main(sandbox, args="--user alice", body=_trusted_binaries(ug_target))
    assert res.returncode == 0, res.stderr
    assert not policy.exists() and not unit.exists() and not (home / ".ucode").exists()
    assert not ug_bin.exists()


def _mdm_tools_sandbox(sandbox: dict[str, object]) -> dict[str, Path]:
    """Shared setup: an MDM deployment with Node and npm companions under the sandbox."""
    root = sandbox["root"]
    alice_home = root / "home/alice"
    alice_home.mkdir(parents=True)
    _set_users(sandbox, [("alice", 502, str(alice_home))])
    _install_id(sandbox["mocks"], {"alice": 502})  # type: ignore[arg-type]
    prefix = root / "usr/local/unity-gateway"
    ug_target = prefix / "tools/unity-gateway/bin/ug"
    _fake_ug(ug_target, root)
    node_bin = prefix / "node/bin"
    node_bin.mkdir(parents=True)
    # A fake npm that uninstalls global packages like the real one.
    _executable(
        node_bin / "npm",
        'if [ "$1" = uninstall ]; then\n'
        f'  rm -rf -- {shlex.quote(str(root))}/usr/local/lib/node_modules/"$3"\n'
        f'  case "$3" in @anthropic-ai/claude-code) rm -f {shlex.quote(str(root / "usr/local/bin/claude"))} ;; '
        f"@openai/codex) rm -f {shlex.quote(str(root / 'usr/local/bin/codex'))} ;; esac\n"
        "fi\n"
        "exit 0\n",
    )
    for name in ("node", "npx"):
        _executable(node_bin / name, "exit 0\n")
    bin_dir = root / "usr/local/bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "ug").symlink_to(ug_target)
    for name in ("node", "npm", "npx"):
        (bin_dir / name).symlink_to(prefix / f"node/bin/{name}")
    modules = root / "usr/local/lib/node_modules"
    (modules / "@anthropic-ai/claude-code").mkdir(parents=True)
    (modules / "@openai/codex").mkdir(parents=True)
    (modules / "@anthropic-ai/claude-code/cli.js").write_text("#!/usr/bin/env node\n")
    (modules / "@openai/codex/codex.js").write_text("#!/usr/bin/env node\n")
    (bin_dir / "claude").symlink_to("../lib/node_modules/@anthropic-ai/claude-code/cli.js")
    (bin_dir / "codex").symlink_to("../lib/node_modules/@openai/codex/codex.js")
    # The standalone Databricks CLI must never be removed.
    _executable(bin_dir / "databricks", "exit 0\n")
    return {"root": root, "prefix": prefix, "bin_dir": bin_dir, "modules": modules}


@linux_only
def test_sandboxed_default_run_preserves_companions_and_records_witness(
    sandbox: dict[str, object],
) -> None:
    """Without --remove-mdm-tools, Node and npm companions stay and a follow-up witness is kept."""
    setup = _mdm_tools_sandbox(sandbox)
    prefix, bin_dir = setup["prefix"], setup["bin_dir"]
    ug_target = prefix / "tools/unity-gateway/bin/ug"

    res = _run_main(
        sandbox,
        args="--user alice",
        body=_trusted_binaries(ug_target)
        + "\ntrusted_directory() { return 0; }\n"
        + _stub_user_command(),
    )
    assert res.returncode == 0, res.stderr
    # Companion tools and Node stay; the ug runtime and its link are removed.
    assert (prefix / "node").exists()
    assert (bin_dir / "node").exists()
    assert (bin_dir / "claude").exists() and (bin_dir / "codex").exists()
    assert (setup["modules"] / "@anthropic-ai/claude-code").exists()
    assert (bin_dir / "databricks").exists()
    assert not (bin_dir / "ug").exists()
    assert not (prefix / "tools").exists()
    # The witness lets a later --remove-mdm-tools finish the job.
    witness = prefix / "uninstalled-mdm-tools.json"
    assert json.loads(witness.read_text()) == {"uninstalled": True}

    # The follow-up run with --remove-mdm-tools clears the companions and the witness.
    trusted = _trusted_binaries(
        bin_dir / "node", bin_dir / "npm", bin_dir / "claude", bin_dir / "codex"
    )
    res2 = _run_main(
        sandbox,
        args="--user alice --remove-mdm-tools",
        body=trusted + "\n" + _stub_user_command(),
    )
    assert res2.returncode == 0, res2.stderr
    assert not (prefix / "node").exists()
    for name in ("node", "npm", "npx", "claude", "codex"):
        assert not (bin_dir / name).exists(), name
    assert not (setup["modules"] / "@anthropic-ai/claude-code").exists()
    assert not (setup["modules"] / "@openai/codex").exists()
    assert not witness.exists()
    assert (bin_dir / "databricks").exists()
    assert not prefix.exists()


@pytest.mark.parametrize(
    "bin_name,pkg", [("claude", "@anthropic-ai/claude-code"), ("codex", "@openai/codex")]
)
@pytest.mark.parametrize("npm_trusted", [False, True])
@linux_only
def test_missing_companion_link_still_removes_trusted_package(
    sandbox: dict[str, object], bin_name: str, pkg: str, npm_trusted: bool
) -> None:
    setup = _mdm_tools_sandbox(sandbox)
    prefix, bin_dir, modules = setup["prefix"], setup["bin_dir"], setup["modules"]
    (bin_dir / bin_name).unlink()
    pkg_dir = modules / pkg
    ug_target = prefix / "tools/unity-gateway/bin/ug"
    npm_bins = (bin_dir / "node", bin_dir / "npm") if npm_trusted else ()
    trusted = _trusted_binaries(ug_target, bin_dir / "claude", bin_dir / "codex", *npm_bins)
    body = (
        trusted
        + f'\ntrusted_directory() {{ [ "$1" = {shlex.quote(str(pkg_dir))} ]; }}\n'
        + _stub_user_command()
    )
    res = _run_main(sandbox, args="--user alice --remove-mdm-tools", body=body)
    assert res.returncode == 0, res.stderr
    assert not pkg_dir.exists() and not (prefix / "node").exists()
    assert not (bin_dir / bin_name).exists()


@pytest.mark.parametrize(
    "bin_name,pkg,other",
    [("claude", "@anthropic-ai/claude-code", "codex"), ("codex", "@openai/codex", "claude")],
)
@linux_only
def test_untrusted_companion_link_and_package_are_preserved(
    sandbox: dict[str, object], bin_name: str, pkg: str, other: str
) -> None:
    setup = _mdm_tools_sandbox(sandbox)
    prefix, bin_dir, modules = setup["prefix"], setup["bin_dir"], setup["modules"]
    ug_target = prefix / "tools/unity-gateway/bin/ug"
    trusted = _trusted_binaries(ug_target, bin_dir / "node", bin_dir / "npm", bin_dir / other)
    res = _run_main(
        sandbox, args="--user alice --remove-mdm-tools", body=trusted + "\n" + _stub_user_command()
    )
    assert res.returncode == 0, res.stderr
    assert "not root-owned; may be user-installed" in res.stderr
    assert (bin_dir / bin_name).is_symlink() and (modules / pkg).exists()
    assert (prefix / "node").exists()
    assert all((bin_dir / name).exists() for name in ("node", "npm", "npx"))


@linux_only
def test_untrusted_companion_package_is_not_removed_through_another_link(
    sandbox: dict[str, object],
) -> None:
    setup = _mdm_tools_sandbox(sandbox)
    prefix, bin_dir, modules = setup["prefix"], setup["bin_dir"], setup["modules"]
    (bin_dir / "claude").unlink()
    (bin_dir / "claude").symlink_to("../lib/node_modules/@openai/codex/codex.js")
    ug_target = prefix / "tools/unity-gateway/bin/ug"
    trusted = _trusted_binaries(ug_target, bin_dir / "node", bin_dir / "npm", bin_dir / "claude")
    res = _run_main(
        sandbox, args="--user alice --remove-mdm-tools", body=trusted + "\n" + _stub_user_command()
    )
    assert res.returncode == 0, res.stderr
    assert (bin_dir / "codex").is_symlink() and (bin_dir / "claude").is_symlink()
    assert (modules / "@openai/codex").exists() and (prefix / "node").exists()


@pytest.mark.parametrize("location", ["usr-local", "node-prefix"])
@linux_only
def test_sandboxed_remove_mdm_tools_keeps_node_for_foreign_npm_packages(
    sandbox: dict[str, object], location: str
) -> None:
    """A foreign global npm package keeps the shared Node runtime and its symlinks."""
    setup = _mdm_tools_sandbox(sandbox)
    prefix, bin_dir = setup["prefix"], setup["bin_dir"]
    ug_target = prefix / "tools/unity-gateway/bin/ug"
    modules = setup["modules"] if location == "usr-local" else prefix / "node/lib/node_modules"
    foreign = modules / "express"
    foreign.mkdir(parents=True)

    trusted = _trusted_binaries(
        ug_target, bin_dir / "node", bin_dir / "npm", bin_dir / "claude", bin_dir / "codex"
    )
    res = _run_main(
        sandbox,
        args="--user alice --remove-mdm-tools",
        body=trusted + "\n" + _stub_user_command(),
    )
    assert res.returncode == 0, res.stderr
    # MDM npm companions are gone, but Node stays for the unrelated express package.
    assert not (bin_dir / "claude").exists()
    assert not (bin_dir / "codex").exists()
    assert not (setup["modules"] / "@anthropic-ai/claude-code").exists()
    assert not (setup["modules"] / "@openai/codex").exists()
    assert foreign.exists()
    assert (prefix / "node").exists()
    for name in ("node", "npm", "npx"):
        assert (bin_dir / name).exists(), name
    assert (bin_dir / "databricks").exists()


@linux_only
def test_bundled_node_packages_do_not_block_mdm_node_removal(sandbox: dict[str, object]) -> None:
    setup = _mdm_tools_sandbox(sandbox)
    prefix, bin_dir = setup["prefix"], setup["bin_dir"]
    for name in ("npm", "corepack", "@anthropic-ai/claude-code", "@openai/codex"):
        (prefix / "node/lib/node_modules" / name).mkdir(parents=True)
    ug_target = prefix / "tools/unity-gateway/bin/ug"
    trusted = _trusted_binaries(
        ug_target, bin_dir / "node", bin_dir / "npm", bin_dir / "claude", bin_dir / "codex"
    )
    res = _run_main(
        sandbox, args="--user alice --remove-mdm-tools", body=trusted + "\n" + _stub_user_command()
    )
    assert res.returncode == 0, res.stderr
    assert not (prefix / "node").exists()
    assert all(not (bin_dir / name).exists() for name in ("node", "npm", "npx"))


@pytest.mark.parametrize(
    "unsafe_path",
    [
        "node-modules-symlink",
        "node-modules-file",
        "anthropic-scope-symlink",
        "openai-scope-symlink",
        "unreadable-scope",
    ],
)
@linux_only
def test_unsafe_node_modules_retain_mdm_node(
    sandbox: dict[str, object], tmp_path: Path, unsafe_path: str
) -> None:
    setup = _mdm_tools_sandbox(sandbox)
    prefix, bin_dir, modules = setup["prefix"], setup["bin_dir"], setup["modules"]
    if unsafe_path == "node-modules-symlink":
        shutil.rmtree(modules)
        target = tmp_path / "external-node-modules"
        target.mkdir()
        modules.symlink_to(target, target_is_directory=True)
    elif unsafe_path == "node-modules-file":
        shutil.rmtree(modules)
        modules.write_text("not a directory")
    elif unsafe_path.endswith("scope-symlink"):
        scope = modules / ("@anthropic-ai" if unsafe_path.startswith("anthropic") else "@openai")
        target = tmp_path / scope.name
        scope.rename(target)
        scope.symlink_to(target, target_is_directory=True)
    else:
        if os.geteuid() == 0:
            pytest.skip("root can read chmod(0) directories")
        (modules / "@openai").chmod(0)

    ug_target = prefix / "tools/unity-gateway/bin/ug"
    trusted = _trusted_binaries(
        ug_target, bin_dir / "node", bin_dir / "npm", bin_dir / "claude", bin_dir / "codex"
    )
    try:
        res = _run_main(
            sandbox,
            args="--user alice --remove-mdm-tools",
            body=trusted + "\n" + _stub_user_command(),
        )
    finally:
        if unsafe_path == "unreadable-scope":
            (modules / "@openai").chmod(0o755)

    assert res.returncode == 1
    assert "Cannot safely inspect" in res.stderr
    assert (prefix / "node").exists()
    for name in ("node", "npm", "npx"):
        assert (bin_dir / name).exists(), name
    assert (bin_dir / "databricks").exists()


@linux_only
def test_sandboxed_remove_mdm_tools_preserves_foreign_node_symlink(
    sandbox: dict[str, object],
) -> None:
    """A node symlink that does not point into the MDM prefix is left in place."""
    setup = _mdm_tools_sandbox(sandbox)
    root, prefix, bin_dir = setup["root"], setup["prefix"], setup["bin_dir"]
    ug_target = prefix / "tools/unity-gateway/bin/ug"
    # Replace the MDM node link with a foreign one; npm/npx keep pointing into the prefix.
    foreign_node = root / "opt/other/node"
    foreign_node.parent.mkdir(parents=True)
    _executable(foreign_node, "exit 0\n")
    (bin_dir / "node").unlink()
    (bin_dir / "node").symlink_to(foreign_node)

    trusted = _trusted_binaries(
        ug_target, bin_dir / "node", bin_dir / "npm", bin_dir / "claude", bin_dir / "codex"
    )
    res = _run_main(
        sandbox,
        args="--user alice --remove-mdm-tools",
        body=trusted + "\n" + _stub_user_command(),
    )
    assert res.returncode == 0, res.stderr
    assert (bin_dir / "node").is_symlink()
    assert (bin_dir / "node").readlink() == foreign_node
    assert not (prefix / "node").exists()
    assert "not linked into" in res.stderr
    assert (bin_dir / "databricks").exists()


@linux_only
def test_remove_mdm_tools_preserves_custom_npm_companion(sandbox: dict[str, object]) -> None:
    setup = _mdm_tools_sandbox(sandbox)
    root, prefix, bin_dir, modules = (
        setup["root"],
        setup["prefix"],
        setup["bin_dir"],
        setup["modules"],
    )
    foreign = root / "opt/custom/lib/node_modules/@anthropic-ai/claude-code/cli.js"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("custom")
    link = bin_dir / "claude"
    link.unlink()
    link.symlink_to(foreign)
    shutil.rmtree(modules / "@anthropic-ai/claude-code")
    ug_target = prefix / "tools/unity-gateway/bin/ug"
    trusted = _trusted_binaries(
        ug_target, bin_dir / "node", bin_dir / "npm", bin_dir / "claude", bin_dir / "codex"
    )
    res = _run_main(
        sandbox, args="--user alice --remove-mdm-tools", body=trusted + "\n" + _stub_user_command()
    )
    assert res.returncode == 0, res.stderr
    assert link.is_symlink() and link.readlink() == foreign
    assert foreign.read_text() == "custom"
    assert not (prefix / "node").exists()


@linux_only
def test_sandboxed_remove_mdm_tools_without_deployment_warns(
    sandbox: dict[str, object],
) -> None:
    """--remove-mdm-tools without an MDM deployment under the prefix only warns."""
    root = sandbox["root"]
    alice_home = root / "home/alice"
    alice_home.mkdir(parents=True)
    _set_users(sandbox, [("alice", 502, str(alice_home))])
    _install_id(sandbox["mocks"], {"alice": 502})  # type: ignore[arg-type]

    res = _run_main(
        sandbox,
        args="--user alice --remove-mdm-tools",
        body=_trusted_binaries() + "\n" + _stub_user_command(),
    )
    assert res.returncode == 0, res.stderr
    assert "Skipping --remove-mdm-tools: no MDM deployment found" in res.stderr


@pytest.mark.parametrize(
    "scenario",
    ["missing", "private", "symlink", "parent-unreadable", "python-untrusted", "python-error"],
)
@linux_only
def test_root_absence_check_requires_confirmed_enoent(tmp_path: Path, scenario: str) -> None:
    home = tmp_path / "home"
    body = ""
    if scenario == "private":
        home.mkdir(mode=0o700)
    elif scenario == "symlink":
        home.symlink_to(tmp_path / "missing")
    elif scenario == "parent-unreadable":
        if os.geteuid() == 0:
            pytest.skip("root can inspect chmod(0) directories")
        parent = tmp_path / "protected"
        parent.mkdir()
        home = parent / "home"
        parent.chmod(0)
    elif scenario == "python-untrusted":
        body = "resolve_trusted_python() { return 1; }; "
    elif scenario == "python-error":
        python = tmp_path / "python"
        _executable(python, "exit 1\n")
        body = f"resolve_trusted_python() {{ printf %s {shlex.quote(str(python))}; }}; "
    try:
        res = _run_sourced(body + f"home_absent_for_root {shlex.quote(str(home))}")
    finally:
        if scenario == "parent-unreadable":
            parent.chmod(0o755)
    assert (res.returncode == 0) is (scenario == "missing")


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
@linux_only
def test_absent_user_home_selection(
    sandbox: dict[str, object], explicit: bool, dry_run: bool
) -> None:
    root = sandbox["root"]
    _set_users(sandbox, [("neverloggedin", 1500, str(root / "nonexistent"))])
    _install_id(sandbox["mocks"], {"neverloggedin": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    args = ("--dry-run " if dry_run else "") + (
        "--user neverloggedin" if explicit else "--all-users"
    )
    res = _run_main(sandbox, args=args, body=_trusted_binaries(ug_target))
    assert res.returncode == int(explicit), res.stderr
    assert ug_bin.is_symlink() is (explicit or dry_run)
    assert not sandbox["runuser_log"].exists()
    assert not (root / "nonexistent").exists()


@pytest.mark.parametrize("explicit", [False, True])
@linux_only
def test_home_disappearing_during_revert_uses_absent_home_rules(
    sandbox: dict[str, object], explicit: bool
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    body = (
        _trusted_binaries(ug_target)
        + '\nuser_command() { local h=$2; shift 2; case "$*" in *"ug revert"*) rm -rf -- "$h"; return 1 ;; *) return 0 ;; esac; }'
    )
    res = _run_main(sandbox, args="--user alice" if explicit else "--all-users", body=body)
    assert res.returncode == int(explicit), res.stderr
    assert not home.exists()
    assert ug_bin.exists() is explicit


@pytest.mark.parametrize("scenario", ["state", "root-invisible", "unreadable", "home-unreadable"])
@linux_only
def test_unselected_user_with_local_state_retains_runtime(
    sandbox: dict[str, object], scenario: str
) -> None:
    root = sandbox["root"]
    alice = root / "home/alice"
    alice.mkdir(parents=True)
    remote = root / "home/networkuser"
    remote.mkdir()
    if scenario in {"unreadable", "home-unreadable"}:
        if os.geteuid() == 0:
            pytest.skip("root can inspect chmod(0) directories")
        if scenario == "unreadable":
            (remote / ".config").mkdir(mode=0)
        else:
            remote.chmod(0)
    else:
        (remote / ".ucode").mkdir()
    _set_users(sandbox, [("alice", 1500, str(alice)), ("networkuser", 1501, str(remote))])
    _install_id(sandbox["mocks"], {"alice": 1500, "networkuser": 1501})
    ug_target, ug_bin = _sandbox_ug(root)
    body = _trusted_binaries(ug_target) + "\n" + _stub_user_command()
    if scenario == "root-invisible":
        body += "\nuser_has_ug_state() { return 1; }"
    try:
        res = _run_main(sandbox, args="--user alice", body=body)
    finally:
        if scenario == "unreadable":
            (remote / ".config").chmod(0o755)
        elif scenario == "home-unreadable":
            remote.chmod(0o755)
    assert res.returncode == 1
    assert "Unselected user profile" in res.stderr
    assert ug_bin.is_symlink()
    if scenario not in {"unreadable", "home-unreadable"}:
        assert (remote / ".ucode").exists()


@pytest.mark.parametrize("selection", ["--all-users", "--user alice"])
@pytest.mark.parametrize(
    "policy_url", [None, "http://127.0.0.1:4321/v1", "http://127.0.0.1:24680/copilot-seat-relay"]
)
@linux_only
def test_missing_home_never_enters_runuser(
    sandbox: dict[str, object], selection: str, policy_url: str | None
) -> None:
    root = sandbox["root"]
    alice = root / "home/alice"
    alice.mkdir(parents=True)
    ghost = root / "home/ghost"
    _set_users(sandbox, [("alice", 1500, str(alice)), ("ghost", 1501, str(ghost))])
    _install_id(sandbox["mocks"], {"alice": 1500, "ghost": 1501})
    if policy_url:
        policy = root / "etc/github-copilot/managed-settings.json"
        policy.parent.mkdir(parents=True)
        policy.write_text(json.dumps({"copilotInferenceUrl": policy_url}))
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(sandbox, args=selection, body=_trusted_binaries(ug_target))
    active_policy = policy_url == "http://127.0.0.1:24680/copilot-seat-relay"
    assert res.returncode == int(active_policy), res.stderr
    assert ug_bin.exists() is active_policy
    assert "ghost" not in sandbox["runuser_log"].read_text().splitlines()
    assert not ghost.exists()


@linux_only
def test_existing_private_home_is_inspected_as_owner(sandbox: dict[str, object]) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    home.chmod(0o700)
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    body = (
        _trusted_binaries(ug_target, ug_bin)
        + "\nuser_has_ug_state() { return 1; }\nhome_absent_for_root() { return 1; }"
    )
    res = _run_main(sandbox, args="--all-users", body=body)
    assert res.returncode == 0, res.stderr
    assert "alice" in sandbox["runuser_log"].read_text().splitlines()
    assert (home / ".ug-revert-ran").exists()
    assert not (home / ".ucode").exists() and not ug_bin.exists()


@pytest.mark.parametrize("unseen", [False, True])
@linux_only
def test_owner_cleared_home_is_not_rechecked_as_root(
    sandbox: dict[str, object], unseen: bool
) -> None:
    root = sandbox["root"]
    alice = root / "users/alice"
    alice.mkdir(parents=True)
    bob = root / "home/bob"
    bob.mkdir(parents=True, mode=0o700)
    unknown = root / "home/unlisted"
    if unseen:
        unknown.mkdir(mode=0o700)
    _set_users(sandbox, [("alice", 1500, str(alice)), ("bob", 1501, str(bob))])
    _install_id(sandbox["mocks"], {"alice": 1500, "bob": 1501})
    _executable(
        sandbox["mocks"] / "stat",
        f"""case "${{4:-}}" in
{shlex.quote(str(bob))}) printf '1501\\n' ;;
{shlex.quote(str(unknown))}) printf '1502\\n' ;;
*) exec /usr/bin/stat "$@" ;;
esac
""",
    )
    ug_target, ug_bin = _sandbox_ug(root)
    root_probe = (
        f'user_has_ug_state() {{ case "$1" in {shlex.quote(str(bob))}|'
        f"{shlex.quote(str(unknown))}) return 0 ;; *) return 1 ;; esac; }}"
    )
    res = _run_main(
        sandbox,
        args="--user alice",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command() + "\n" + root_probe,
    )
    assert res.returncode == int(unseen), res.stderr
    assert ug_bin.exists() is unseen
    log = sandbox["runuser_log"].read_text().splitlines()
    assert "bob" in log and "unlisted" not in log


@linux_only
def test_owner_cleared_home_replaced_by_symlink_still_retains_runtime(
    sandbox: dict[str, object], tmp_path: Path
) -> None:
    root = sandbox["root"]
    alice = root / "users/alice"
    alice.mkdir(parents=True)
    bob = root / "home/bob"
    bob.mkdir(parents=True)
    target = tmp_path / "external"
    (target / ".ucode").mkdir(parents=True)
    _set_users(sandbox, [("alice", 1500, str(alice)), ("bob", 1501, str(bob))])
    _install_id(sandbox["mocks"], {"alice": 1500, "bob": 1501})
    ug_target, ug_bin = _sandbox_ug(root)
    probe = (
        "user_has_ug_state_for_user() { UG_USER_STATE_UNCERTAIN=0; UG_USER_HOME_ABSENT=0; "
        f'if [ "$1" = bob ]; then rmdir "$2"; ln -s {shlex.quote(str(target))} "$2"; fi; return 1; }}'
    )
    res = _run_main(
        sandbox,
        args="--user alice",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command() + "\n" + probe,
    )
    assert res.returncode == 1
    assert bob.is_symlink() and (target / ".ucode").exists() and ug_bin.exists()
    assert "Discovered symlinked home" in res.stderr


@linux_only
def test_unselected_user_inspection_resolves_runuser_when_no_target_is_valid(
    sandbox: dict[str, object],
) -> None:
    root = sandbox["root"]
    home = root / "home/bob"
    (home / ".ucode").mkdir(parents=True)
    _set_users(sandbox, [("bob", 1500, str(home))])
    _install_id(sandbox["mocks"], {"bob": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(sandbox, args="--user missing", body=_trusted_binaries(ug_target))
    assert res.returncode == 1
    assert "bob" in sandbox["runuser_log"].read_text().splitlines()
    assert (home / ".ucode").exists() and ug_bin.exists()


@pytest.mark.parametrize("has_state", [False, True])
@linux_only
def test_unselected_user_under_linked_home_parent(
    sandbox: dict[str, object], has_state: bool
) -> None:
    root = sandbox["root"]
    alice = root / "users/alice"
    alice.mkdir(parents=True)
    remote = root / "var/home/bob"
    remote.mkdir(parents=True)
    if has_state:
        (remote / ".ucode").mkdir()
    (root / "home").symlink_to(root / "var/home")
    _set_users(sandbox, [("alice", 1500, str(alice)), ("bob", 1501, str(root / "home/bob"))])
    _install_id(sandbox["mocks"], {"alice": 1500, "bob": 1501})
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(
        sandbox,
        args="--user alice",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(),
    )
    assert res.returncode == int(has_state), res.stderr
    assert ug_bin.exists() is has_state
    assert (root / "usr/local/unity-gateway/tools").exists() is has_state
    assert (remote / ".ucode").exists() is has_state


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("selection", ["selected", "unselected"])
@linux_only
def test_runuser_resolution_failure_retains_runtime(
    sandbox: dict[str, object], dry_run: bool, missing: bool, selection: str
) -> None:
    root = sandbox["root"]
    names = ("alice",) if selection == "selected" else ("alice", "bob", "carol")
    entries = []
    for uid, name in enumerate(names, start=1500):
        home = root / "home" / name
        (home / ".ucode").mkdir(parents=True)
        entries.append((name, uid, str(home)))
    _set_users(sandbox, entries)
    _install_id(sandbox["mocks"], {name: uid for name, uid, _ in entries})
    ug_target, ug_bin = _sandbox_ug(root)
    (sandbox["mocks"] / "runuser").unlink()
    body = _trusted_binaries(ug_target)
    if missing:
        body += '\ncommand() { if [ "$1" = -v ] && [ "$2" = runuser ]; then return 1; else builtin command "$@"; fi; }'
    args = ("--dry-run " if dry_run else "") + (
        "--user alice" if selection == "selected" else "--user missing"
    )
    res = _run_main(sandbox, args=args, body=body)
    assert res.returncode == 1
    message = "Cannot find runuser" if missing else "Refusing untrusted runuser"
    assert res.stderr.count(message) == 1
    assert "Unselected user profile" not in res.stderr
    assert "failures:" in res.stdout and "failures: 0" not in res.stdout
    assert ug_bin.is_symlink() and all((Path(home) / ".ucode").exists() for _, _, home in entries)
    assert not sandbox["runuser_log"].exists()


@linux_only
def test_machine_uv_uninstall_failure_is_reported(sandbox: dict[str, object]) -> None:
    root = sandbox["root"]
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    _fake_ug(ug_target, root)
    uv = root / "usr/local/bin/uv"
    uv.parent.mkdir(parents=True)
    _executable(
        uv,
        """if [ "$1 $2" = "tool list" ] && [ -n "${UV_TOOL_DIR:-}" ]; then printf 'unity-gateway 1.0\\n'; fi
if [ "$1 $2" = "tool uninstall" ]; then exit 1; fi
""",
    )
    res = _run_main(sandbox, args="--all-users", body=_trusted_binaries(ug_target, uv))
    assert res.returncode == 0, res.stderr
    assert "Could not uninstall machine uv tool unity-gateway" in res.stderr
    assert not (root / "usr/local/unity-gateway/tools").exists()


@linux_only
def test_root_user_uv_install_is_removed(sandbox: dict[str, object], tmp_path: Path) -> None:
    root = sandbox["root"]
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})
    root_ug = root / "root/.local/bin/ug"
    root_ug.parent.mkdir(parents=True)
    _executable(root_ug, "exit 0\n")
    uv = root / "usr/local/bin/uv"
    uv.parent.mkdir(parents=True)
    log = tmp_path / "root-uv.log"
    _executable(
        uv,
        f"""printf '%s\\n' "$*" >> {shlex.quote(str(log))}
if [ "$1 $2" = "tool list" ] && [ -z "${{UV_TOOL_DIR:-}}" ]; then printf 'unity-gateway 1.0\\n'; fi
if [ "$1 $2" = "tool uninstall" ]; then rm -f {shlex.quote(str(root_ug))}; fi
""",
    )
    res = _run_main(sandbox, args="--all-users", body=_trusted_binaries(root_ug, uv))
    assert res.returncode == 0, res.stderr
    assert not root_ug.exists()
    assert "tool uninstall unity-gateway" in log.read_text()


@pytest.mark.parametrize("dangling", [False, True])
@linux_only
def test_unsafe_witness_is_not_written_outside_prefix(
    sandbox: dict[str, object], tmp_path: Path, dangling: bool
) -> None:
    setup = _mdm_tools_sandbox(sandbox)
    prefix = setup["prefix"]
    witness = prefix / "uninstalled-mdm-tools.json"
    outside = tmp_path / "outside.json"
    if dangling:
        witness.symlink_to(outside)
        trust = "trusted_directory() { return 0; }"
    else:
        _executable(
            sandbox["mocks"] / "stat",
            f"""if [ "$3" = {shlex.quote(str(prefix))} ]; then printf '0 777\\n'
else printf '0 755\\n'; fi
""",
        )
        trust = ""
    ug_target = prefix / "tools/unity-gateway/bin/ug"
    res = _run_main(
        sandbox,
        args="--user alice",
        body=_trusted_binaries(ug_target) + "\n" + trust + "\n" + _stub_user_command(),
    )
    assert res.returncode == 1
    assert "unsafe MDM witness" in res.stderr
    assert not outside.exists()
    assert not witness.exists()
    assert (prefix / "node").exists()


@linux_only
def test_failed_npm_uninstall_preserves_node_and_witness(sandbox: dict[str, object]) -> None:
    setup = _mdm_tools_sandbox(sandbox)
    prefix, bin_dir = setup["prefix"], setup["bin_dir"]
    witness = prefix / "uninstalled-mdm-tools.json"
    witness.write_text('{"uninstalled":true}\n')
    _executable(prefix / "node/bin/npm", "exit 1\n")
    ug_target = prefix / "tools/unity-gateway/bin/ug"
    trusted = _trusted_binaries(
        ug_target, bin_dir / "node", bin_dir / "npm", bin_dir / "claude", bin_dir / "codex"
    )
    res = _run_main(
        sandbox, args="--user alice --remove-mdm-tools", body=trusted + "\n" + _stub_user_command()
    )
    assert res.returncode == 1
    assert (prefix / "node").exists() and witness.exists()
    assert (setup["modules"] / "@anthropic-ai/claude-code").exists()
    assert all((bin_dir / name).is_symlink() for name in ("node", "npm", "npx"))


@linux_only
def test_failed_system_npm_cleanup_records_witness_for_retry(sandbox: dict[str, object]) -> None:
    setup = _mdm_tools_sandbox(sandbox)
    prefix, bin_dir, modules = setup["prefix"], setup["bin_dir"], setup["modules"]
    shutil.rmtree(prefix / "node")
    for name in ("node", "npm", "npx"):
        (bin_dir / name).unlink()
    _executable(bin_dir / "node", "exit 0\n")
    _executable(bin_dir / "npm", "exit 1\n")
    ug_target = prefix / "tools/unity-gateway/bin/ug"
    trusted = _trusted_binaries(
        ug_target, bin_dir / "node", bin_dir / "npm", bin_dir / "claude", bin_dir / "codex"
    )
    body = trusted + "\ntrusted_directory() { return 0; }\n" + _stub_user_command()
    first = _run_main(sandbox, args="--user alice --remove-mdm-tools", body=body)
    witness = prefix / "uninstalled-mdm-tools.json"
    assert first.returncode == 1
    assert json.loads(witness.read_text()) == {"uninstalled": True}
    assert prefix.exists() and (modules / "@anthropic-ai/claude-code").exists()
    _executable(
        bin_dir / "npm",
        'if [ "$1" = uninstall ]; then\n'
        f'  rm -rf -- {shlex.quote(str(modules))}/"$3"\n'
        f'  case "$3" in @anthropic-ai/claude-code) rm -f {shlex.quote(str(bin_dir / "claude"))} ;; '
        f"@openai/codex) rm -f {shlex.quote(str(bin_dir / 'codex'))} ;; esac\n"
        "fi\n",
    )
    retry_body = (
        _trusted_binaries(bin_dir / "node", bin_dir / "npm", bin_dir / "claude", bin_dir / "codex")
        + "\ntrusted_directory() { return 0; }\n"
        + _stub_user_command()
    )
    second = _run_main(sandbox, args="--user alice --remove-mdm-tools", body=retry_body)
    assert second.returncode == 0, second.stderr
    assert not witness.exists() and not prefix.exists()
    assert not (modules / "@anthropic-ai/claude-code").exists()
    assert not (bin_dir / "claude").exists()
    assert (bin_dir / "node").exists() and (bin_dir / "npm").exists()


@linux_only
@pytest.mark.parametrize(
    "message,bus_present,benign",
    [
        ("stop failed", False, False),
        ("Failed to connect to bus", False, True),
        ("Failed to connect to bus", True, False),
    ],
)
def test_systemctl_failure_preserves_state_unless_bus_unavailable(
    sandbox: dict[str, object], tmp_path: Path, message: str, bus_present: bool, benign: bool
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    units = home / ".config/systemd/user"
    units.mkdir(parents=True)
    unit = units / "ug-background.service"
    unit.write_text("# Managed by unity-gateway; do not edit.\n")
    wants = units / "default.target.wants"
    wants.mkdir()
    (wants / unit.name).symlink_to("../" + unit.name)
    user_bin = home / ".local/bin"
    user_bin.mkdir(parents=True)
    _executable(user_bin / "systemctl", f"printf '%s\\n' {shlex.quote(message)} >&2; exit 1\n")
    uv_log = tmp_path / "uv.log"
    _executable(user_bin / "uv", f"touch {shlex.quote(str(uv_log))}\n")
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    with socket.socket(socket.AF_UNIX) as bus:
        if bus_present:
            runtime = root / "run/user/1500"
            runtime.mkdir(parents=True)
            fd = os.open(runtime, os.O_RDONLY | os.O_DIRECTORY)
            try:
                bus.bind(f"/proc/self/fd/{fd}/bus")
            finally:
                os.close(fd)
        res = _run_main(
            sandbox,
            args="--skip-revert --purge-agent-settings --user alice",
            body=_trusted_binaries(ug_target),
        )
    assert res.returncode == (0 if benign else 1), res.stderr
    assert unit.exists() is not benign
    assert (wants / unit.name).is_symlink() is not benign
    assert (home / ".ucode").exists() is not benign
    assert ug_bin.exists() is not benign
    if not benign:
        assert not uv_log.exists()
        assert "Could not disable and stop" in res.stderr


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("purge", [False, True])
@linux_only
def test_skip_revert_exit_reflects_retained_runtime(
    sandbox: dict[str, object], dry_run: bool, purge: bool
) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    args = ("--dry-run " if dry_run else "") + "--skip-revert "
    args += ("--purge-agent-settings " if purge else "") + "--user alice"
    res = _run_main(sandbox, args=args, body=_trusted_binaries(ug_target))
    assert res.returncode == int(not dry_run and not purge), res.stderr
    assert (home / ".ucode").exists() is (dry_run or not purge)
    assert ug_bin.exists() is (dry_run or not purge)


@linux_only
@pytest.mark.parametrize("purge", [False, True])
def test_skip_revert_preserves_admin_policy_without_retaining_runtime(
    sandbox: dict[str, object], purge: bool
) -> None:
    root = sandbox["root"]
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})
    policy = root / "etc/codex/config.toml"
    policy.parent.mkdir(parents=True)
    policy.write_text('model = "admin-model"\n')
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(
        sandbox,
        args="--skip-revert --all-users" + (" --purge-agent-settings" if purge else ""),
        body=_trusted_binaries(ug_target),
    )
    assert res.returncode == 0, res.stderr
    assert policy.read_text() == 'model = "admin-model"\n'
    assert not ug_bin.exists()


@linux_only
@pytest.mark.parametrize("scenario", ["absent", "selected", "unselected"])
def test_sssd_user_home_selection(sandbox: dict[str, object], scenario: str) -> None:
    root = sandbox["root"]
    alice = root / "home/alice"
    alice.mkdir(parents=True)
    home = root / "home/jdoe"
    if scenario != "absent":
        (home / ".ucode").mkdir(parents=True)
    name = "jdoe@corp.com"
    _set_users(sandbox, [("alice", 1500, str(alice)), (name, 1501, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500, name: 1501})
    ug_target, ug_bin = _sandbox_ug(root)
    args = {
        "selected": "--user jdoe@corp.com",
        "unselected": "--user alice",
        "absent": "--all-users",
    }[scenario]
    res = _run_main(
        sandbox, args=args, body=_trusted_binaries(ug_target) + "\n" + _stub_user_command()
    )
    assert res.returncode == (1 if scenario == "unselected" else 0), res.stderr
    assert ug_bin.exists() is (scenario == "unselected")
    assert (home / ".ucode").exists() is (scenario == "unselected")


@pytest.mark.parametrize("selection", ["--all-users", "--user alice", "--user 'alice$'"])
@pytest.mark.parametrize(
    "home_state",
    ["state", "empty", "absent", "symlink", "file", "unresolved", "unreadable-ancestor"],
)
@linux_only
def test_invalid_enumerated_user_home_retention(
    sandbox: dict[str, object], selection: str, home_state: str
) -> None:
    root = sandbox["root"]
    alice = root / "home/alice"
    alice.mkdir(parents=True)
    invalid = root / "home/invalid"
    if home_state == "unreadable-ancestor":
        if os.geteuid() == 0:
            pytest.skip("root can inspect chmod(0) directories")
        invalid = root / "outside/protected/invalid"
        (invalid / ".ucode").mkdir(parents=True)
        invalid.parent.chmod(0)
    elif home_state == "state":
        (invalid / ".ucode").mkdir(parents=True)
    elif home_state == "empty":
        invalid.mkdir()
    elif home_state == "symlink":
        target = root / "home/other"
        target.mkdir()
        invalid.symlink_to(target)
    elif home_state == "file":
        invalid.write_text("not a directory")
    home_entry = "" if home_state == "unresolved" else str(invalid)
    _set_users(sandbox, [("alice", 1500, str(alice)), ("alice$", 1501, home_entry)])
    _install_id(sandbox["mocks"], {"alice": 1500, "alice$": 1501})
    ug_target, ug_bin = _sandbox_ug(root)
    try:
        res = _run_main(
            sandbox, args=selection, body=_trusted_binaries(ug_target) + "\n" + _stub_user_command()
        )
    finally:
        if home_state == "unreadable-ancestor":
            invalid.parent.chmod(0o755)
    explicitly_invalid = selection == "--user 'alice$'"
    retained = explicitly_invalid or home_state in {
        "state",
        "symlink",
        "file",
        "unresolved",
        "unreadable-ancestor",
    }
    assert res.returncode == int(retained), res.stderr
    assert ug_bin.exists() is retained
    if explicitly_invalid:
        message = "Refusing invalid user entry: alice$"
    elif retained:
        message = "Cannot safely inspect invalid enumerated user alice$"
    else:
        message = "Skipping invalid enumerated user entry: alice$"
    assert res.stderr.count(message) == 1
    if home_state in {"state", "unreadable-ancestor"}:
        assert (invalid / ".ucode").exists()


@linux_only
def test_invalid_nss_name_is_literal_in_deduplication(
    sandbox: dict[str, object], tmp_path: Path
) -> None:
    root = sandbox["root"]
    home = root / "users/invalid"
    home.mkdir(parents=True)
    marker = tmp_path / "injected"
    name = f"user$(touch {marker})"
    _set_users(sandbox, [(name, 1500, str(home))])
    _install_id(sandbox["mocks"], {name: 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(sandbox, args="--all-users", body=_trusted_binaries(ug_target))
    assert res.returncode == 0, res.stderr
    assert not marker.exists() and not ug_bin.exists()


@pytest.mark.parametrize("resolved", [False, True])
@linux_only
def test_nss_without_enumeration_discovers_or_retains_home(
    sandbox: dict[str, object], resolved: bool
) -> None:
    root = sandbox["root"]
    alice = root / "home/alice"
    alice.mkdir(parents=True)
    domain = root / "home/domainuser"
    (domain / ".ucode").mkdir(parents=True)
    _set_users(sandbox, [("alice", 1500, str(alice))])
    _install_id(sandbox["mocks"], {"alice": 1500, "domainuser": 1501})
    record = f"domainuser:x:1501:1501::{domain}:/bin/bash"
    _executable(
        sandbox["mocks"] / "getent",
        'printf "%s\\n" "$*" >> "$UG_GETENT_LOG"\n'
        'if [ "$#" -eq 1 ]; then /bin/cat "$UG_USERS_FILE"\n'
        + (
            f'elif [ "$2" = 1501 ] || [ "$2" = domainuser ]; then printf "%s\\n" {shlex.quote(record)}\n'
            if resolved
            else ""
        )
        + 'else /usr/bin/awk -F: -v u="$2" \'$1 == u || $3 == u\' "$UG_USERS_FILE"; fi\n',
    )
    _executable(
        sandbox["mocks"] / "stat",
        f'if [ "${{4:-}}" = {shlex.quote(str(domain))} ] && [ "$2" = "%u" ]; then printf "1501\\n"\n'
        'else exec /usr/bin/stat "$@"; fi\n',
    )
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(
        sandbox, args="--all-users", body=_trusted_binaries(ug_target) + "\n" + _stub_user_command()
    )
    assert res.returncode == (0 if resolved else 1), res.stderr
    assert (domain / ".ucode").exists() is not resolved
    assert ug_bin.exists() is not resolved
    assert "passwd 1501" in sandbox["getent_log"].read_text()  # type: ignore[attr-defined]


@linux_only
def test_discovered_nss_uids_are_looked_up_in_one_batch(sandbox: dict[str, object]) -> None:
    root = sandbox["root"]
    alice = root / "home/alice"
    alice.mkdir(parents=True)
    first = root / "home/domain-one"
    second = root / "home/domain-two"
    (first / ".ucode").mkdir(parents=True)
    (second / ".ucode").mkdir(parents=True)
    _set_users(sandbox, [("alice", 1500, str(alice))])
    _install_id(sandbox["mocks"], {"alice": 1500, "domain-one": 1501, "domain-two": 1502})
    first_record = f"domain-one:x:1501:1501::{first}:/bin/bash"
    second_record = f"domain-two:x:1502:1502::{second}:/bin/bash"
    _executable(
        sandbox["mocks"] / "getent",
        'printf "%s\\n" "$*" >> "$UG_GETENT_LOG"\n'
        'if [ "$#" -eq 1 ]; then /bin/cat "$UG_USERS_FILE"; exit 0; fi\n'
        'shift\nfor uid in "$@"; do case "$uid" in\n'
        f'1501) printf "%s\\n" {shlex.quote(first_record)} ;;\n'
        f'1502) printf "%s\\n" {shlex.quote(second_record)} ;;\n'
        "esac; done\n",
    )
    _executable(
        sandbox["mocks"] / "stat",
        f"""case "${{4:-}}" in
{shlex.quote(str(first))}) printf '1501\\n' ;;
{shlex.quote(str(second))}) printf '1502\\n' ;;
*) exec /usr/bin/stat "$@" ;;
esac
""",
    )
    res = _run_sandbox_sourced(
        sandbox,
        'trusted_home_scan_directory() { [ -d "$1" ]; }; list_local_user_records',
    )
    assert res.returncode == 0, res.stderr
    assert set(res.stdout.splitlines()) == {
        f"alice\t1500\t{alice}",
        f"domain-one\t1501\t{first}",
        f"domain-two\t1502\t{second}",
    }
    calls = [line.split() for line in sandbox["getent_log"].read_text().splitlines()]
    uid_lookups = [call[1:] for call in calls if call and call[0] == "passwd" and len(call) > 1]
    assert len(uid_lookups) == 1
    assert sorted(uid_lookups[0]) == ["1501", "1502"]


@pytest.mark.parametrize("linked_home", [False, True])
@linux_only
def test_many_absent_nss_homes_are_checked_in_batches(
    sandbox: dict[str, object], tmp_path: Path, linked_home: bool
) -> None:
    root = sandbox["root"]
    if linked_home:
        target = root / "var/home"
        target.mkdir(parents=True)
        (root / "home").symlink_to(target)
    entries = [
        (f"user{uid}" + ("$" if uid % 2 else ""), uid, str(root / "home" / f"user{uid}"))
        for uid in range(1500, 2500)
    ]
    _set_users(sandbox, entries)
    id_log = tmp_path / "id.log"
    _executable(
        sandbox["mocks"] / "id",
        'if [ "$1" = -u ] && [ "$#" -eq 1 ]; then printf "0\\n"; exit 0; fi\n'
        f'printf "%s\\n" "$*" >> {shlex.quote(str(id_log))}\nexit 1\n',
    )
    python_log = tmp_path / "python.log"
    python = tmp_path / "python"
    _executable(
        python,
        f'printf "call\\n" >> {shlex.quote(str(python_log))}\nexec /usr/bin/python3 "$@"\n',
    )
    ug_target, ug_bin = _sandbox_ug(root)
    body = (
        _trusted_binaries(ug_target)
        + f"\nresolve_trusted_python() {{ printf %s {shlex.quote(str(python))}; }}"
    )
    res = _run_main(sandbox, args="--all-users", body=body, timeout=30)
    assert res.returncode == 0, res.stderr
    assert not ug_bin.exists() and not id_log.exists()
    assert "Skipping invalid enumerated user entry" in res.stderr
    getent_calls = sandbox["getent_log"].read_text().splitlines()
    assert 1 <= len(getent_calls) <= 4 and all(call == "passwd" for call in getent_calls)
    assert 1 <= len(python_log.read_text().splitlines()) <= 5


@linux_only
def test_enumerated_existing_users_do_not_need_individual_nss_lookups(
    sandbox: dict[str, object], tmp_path: Path
) -> None:
    root = sandbox["root"]
    entries = []
    for uid in range(1500, 1510):
        home = root / "home" / f"user{uid}"
        home.mkdir(parents=True)
        entries.append((f"user{uid}", uid, str(home)))
    _set_users(sandbox, entries)
    id_log = tmp_path / "id.log"
    _executable(
        sandbox["mocks"] / "id",
        'if [ "$1" = -u ] && [ "$#" -eq 1 ]; then printf "0\\n"; exit 0; fi\n'
        f'printf "%s\\n" "$*" >> {shlex.quote(str(id_log))}\nexit 1\n',
    )
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(sandbox, args="--all-users", body=_trusted_binaries(ug_target))
    assert res.returncode == 0, res.stderr
    assert not ug_bin.exists() and not id_log.exists()
    getent_calls = sandbox["getent_log"].read_text().splitlines()
    assert 1 <= len(getent_calls) <= 4 and all(call == "passwd" for call in getent_calls)
    log = sandbox["runuser_log"].read_text().splitlines()
    assert all(name in log for name, _, _ in entries)


@pytest.mark.parametrize("failure", ["unavailable", "partial-output"])
@linux_only
def test_batch_absence_filter_failure_preserves_all_records(tmp_path: Path, failure: str) -> None:
    records = f"alice\t1500\t{tmp_path / 'missing'}\nbob\t1501\t{tmp_path / 'other'}"
    override = (
        "resolve_trusted_python() { return 1; }; "
        if failure == "unavailable"
        else "filter_absent_user_records() { printf 'partial\\n'; return 1; }; "
    )
    snippet = override + f"load_filtered_user_records {shlex.quote(records)}; "
    snippet += (
        'printf "%s\\nchecked=%s\\n" "$FILTERED_USER_RECORDS" "$FILTERED_USER_RECORDS_CHECKED"'
    )
    res = _run_sourced(snippet)
    assert res.returncode == 0, res.stderr
    assert res.stdout == records + "\nchecked=0\n"


@linux_only
def test_batch_absence_filter_keeps_permission_errors(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root can inspect chmod(0) directories")
    protected = tmp_path / "protected"
    protected.mkdir()
    protected.chmod(0)
    linked = tmp_path / "linked"
    linked.symlink_to(tmp_path / "missing-target")
    records = (
        f"alice\t1500\t{tmp_path / 'missing'}\n"
        f"bob\t1501\t{protected / 'home'}\n"
        f"invalid$\t1502\t{tmp_path / 'also-missing'}\n"
        f"carol\t1503\t{linked / 'home'}\n"
    )
    try:
        res = _run_sourced(f"printf %s {shlex.quote(records)} | filter_absent_user_records")
    finally:
        protected.chmod(0o755)
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == [records.splitlines()[1], records.splitlines()[3]]


@pytest.mark.parametrize("dangling", [False, True])
@linux_only
def test_unenumerated_symlink_home_retains_runtime(
    sandbox: dict[str, object], dangling: bool
) -> None:
    root = sandbox["root"]
    alice = root / "home/alice"
    alice.mkdir(parents=True)
    target = root / "mnt/bob"
    if not dangling:
        (target / ".ucode").mkdir(parents=True)
    link = root / "home/bob"
    link.symlink_to(target)
    _set_users(sandbox, [("alice", 1500, str(alice))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    res = _run_main(
        sandbox, args="--all-users", body=_trusted_binaries(ug_target) + "\n" + _stub_user_command()
    )
    assert res.returncode == 1
    assert link.is_symlink() and ug_bin.exists()
    assert "Discovered symlinked home" in res.stderr
    assert "bob" not in sandbox["runuser_log"].read_text().splitlines()
    if not dangling:
        assert (target / ".ucode").exists()


@linux_only
def test_home_discovery_deduplicates_linked_roots(sandbox: dict[str, object]) -> None:
    root = sandbox["root"]
    target = root / "var/home"
    (target / "domainuser").mkdir(parents=True)
    (root / "home").symlink_to(target)
    _executable(sandbox["mocks"] / "stat", "printf '1501\\n'\n")
    res = _run_sandbox_sourced(
        sandbox, 'trusted_home_scan_directory() { [ -d "$1" ]; }; list_home_directories'
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.split("\0") == [str(root / "home/domainuser"), ""]


@pytest.mark.parametrize("missing", [False, True])
@linux_only
def test_unavailable_setsid_retains_runtime(sandbox: dict[str, object], missing: bool) -> None:
    root = sandbox["root"]
    home = root / "home/alice"
    (home / ".ucode").mkdir(parents=True)
    _set_users(sandbox, [("alice", 1500, str(home))])
    _install_id(sandbox["mocks"], {"alice": 1500})
    ug_target, ug_bin = _sandbox_ug(root)
    (sandbox["mocks"] / "setsid").unlink()
    body = _trusted_binaries(ug_target)
    if missing:
        body += '\ncommand() { if [ "$1" = -v ] && [ "$2" = setsid ]; then return 1; else builtin command "$@"; fi; }'
    res = _run_main(sandbox, args="--user alice", body=body)
    assert res.returncode == 1
    assert "setsid" in res.stderr
    assert (home / ".ucode").exists() and ug_bin.exists()
    assert not sandbox["runuser_log"].exists()


@linux_only
@pytest.mark.parametrize("trusted_python", [False, True])
def test_trusted_python_ignores_path_and_fails_closed_for_witness(
    sandbox: dict[str, object], tmp_path: Path, trusted_python: bool
) -> None:
    mocks = sandbox["mocks"]
    ran = tmp_path / "untrusted-ran"
    _executable(mocks / "python3", f"touch {shlex.quote(str(ran))}\nexit 1\n")
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"agents": {"claude": {"paths": ["/expected"]}}}))
    result = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH; "
        'trusted_binary() { [ "$1" = /usr/bin/python3 ]; }; '
        "trusted_published_marker() { return 0; }; "
        f"extract_published_paths {shlex.quote(str(marker))}"
    )
    assert result.returncode == 0 and result.stdout.strip() == "/expected"
    assert not ran.exists()
    setup = _mdm_tools_sandbox(sandbox)
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})
    (setup["root"] / "home/alice").rmdir()
    prefix = setup["prefix"]
    ug_target = prefix / "tools/unity-gateway/bin/ug"
    trust = (
        _trusted_binaries(ug_target)
        if trusted_python
        else f'trusted_binary() {{ [ "$1" = {shlex.quote(str(ug_target))} ]; }}'
    )
    # Isolate the witness writer from the separate fail-closed root backup check.
    result = _run_main(
        sandbox,
        args="--all-users",
        body=trust
        + "\ntrusted_directory() { return 0; }\nroot_has_managed_backup_manifest() { return 1; }\n"
        + _stub_user_command(),
    )
    assert result.returncode == (0 if trusted_python else 1), result.stderr
    witness = prefix / "uninstalled-mdm-tools.json"
    assert witness.exists() is trusted_python
    if trusted_python:
        assert json.loads(witness.read_text()) == {"uninstalled": True}
    else:
        assert "Could not safely write" in result.stderr
    assert (prefix / "node").exists() and not ran.exists()


@linux_only
def test_witness_only_followup_removes_mdm_companions(sandbox: dict[str, object]) -> None:
    setup = _mdm_tools_sandbox(sandbox)
    prefix, bin_dir = setup["prefix"], setup["bin_dir"]
    shutil.rmtree(prefix / "tools")
    shutil.rmtree(prefix / "node")
    for name in ("ug", "node", "npm", "npx"):
        (bin_dir / name).unlink()
    witness = prefix / "uninstalled-mdm-tools.json"
    witness.write_text('{"uninstalled":true}\n')
    assert all(not (prefix / name).exists() for name in ("tools", "python", "node"))
    result = _run_main(
        sandbox,
        args="--user alice --remove-mdm-tools",
        body=_trusted_binaries(bin_dir / "claude", bin_dir / "codex") + "\n" + _stub_user_command(),
    )
    assert result.returncode == 0, result.stderr
    assert not witness.exists()
    assert not (bin_dir / "claude").exists() and not (bin_dir / "codex").exists()
    assert (bin_dir / "databricks").exists()
