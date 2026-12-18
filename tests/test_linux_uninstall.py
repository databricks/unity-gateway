"""Component tests for scripts/uninstall/linux-uninstall.sh, never running as root."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts/uninstall/linux-uninstall.sh"
pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="GNU tools")


def _executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\nset -eu\n" + body)
    path.chmod(0o755)


def _run_sourced(
    snippet: str, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", f"source {shlex.quote(str(SCRIPT))}\n{snippet}"],
        capture_output=True,
        text=True,
        env=env,
    )


def _rewrite_for_sandbox(source: str, root: Path, runuser: Path) -> str:
    """Redirect absolute system paths to a temp sandbox without touching $HOME."""
    out_lines = []
    for line in source.splitlines(keepends=True):
        # The mocked runuser records its arguments and passes the command through.
        line = line.replace("/usr/sbin/runuser", str(runuser))
        out_lines.append(
            re.sub(
                r"(?<![\w$}])(/usr/local/|/etc/|/root\b)",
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
    users_file = tmp_path / "users"
    users_file.write_text("")
    runuser_log = tmp_path / "runuser.log"
    _executable(
        mocks / "runuser",
        'printf "%s\\n" "$@" >> "$UG_RUNUSER_LOG"\nshift 3\nexec "$@"\n',
    )
    _executable(
        mocks / "getent",
        'if [ "$#" -eq 1 ]; then\n'
        '  cat "$UG_USERS_FILE"\n'
        'elif [ "$#" -eq 2 ]; then\n'
        '  awk -F: -v u="$2" \'$1 == u\' "$UG_USERS_FILE"\n'
        "fi\n",
    )
    # Keep a harmless `code` on PATH so user cleanup never invokes a developer's editor CLI.
    _executable(mocks / "code", "exit 0\n")
    # The machine-wide revert runs ug with HOME=/root; keep the directory present.
    (root / "root").mkdir()
    test_script = tmp_path / "linux-uninstall-sandbox.sh"
    test_script.write_text(_rewrite_for_sandbox(SCRIPT.read_text(), root, mocks / "runuser"))
    test_script.chmod(0o755)
    return {
        "root": root,
        "mocks": mocks,
        "script": test_script,
        "users_file": users_file,
        "runuser_log": runuser_log,
        "env": {"UG_USERS_FILE": str(users_file), "UG_RUNUSER_LOG": str(runuser_log)},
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
) -> subprocess.CompletedProcess[str]:
    """Run main() from the rewritten script with the mock directory first on PATH."""
    script = sandbox["script"]
    mocks = sandbox["mocks"]
    snippet = (
        f"source {shlex.quote(str(script))}\n"
        f"PATH={shlex.quote(str(mocks))}:$PATH\n"
        f"{body}\n"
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
    )


def _stub_user_command(revert_rc: int = 0) -> str:
    """Override user privilege switching like the macOS suite, recording per-user runs."""
    return (
        "user_command() {\n"
        "  local u=$1 h=$2; shift 2\n"
        '  case "$*" in\n'
        f'    *"ug revert"*) return {revert_rc} ;;\n'
        '    *"uv tool"*) return 0 ;;\n'
        '    *) HOME="$h" "$@" ;;\n'
        "  esac\n"
        "}\n"
        "user_has_ug_command() { return 0; }\n"
    )


def _stub_user_command_with_path(mocks: Path, revert_rc: int = 0) -> str:
    """Like _stub_user_command, but pass-through commands see the mock directory."""
    return (
        "user_command() {\n"
        "  local u=$1 h=$2; shift 2\n"
        '  case "$*" in\n'
        f'    *"ug revert"*) return {revert_rc} ;;\n'
        '    *"uv tool"*) return 0 ;;\n'
        f'    *) HOME="$h" PATH={shlex.quote(str(mocks))}:"$PATH" "$@" ;;\n'
        "  esac\n"
        "}\n"
        "user_has_ug_command() { return 0; }\n"
    )


def _trusted_binaries(*paths: Path) -> str:
    cases = "|".join(shlex.quote(str(p)) for p in paths)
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


def test_syntax_check() -> None:
    res = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_help_describes_purge_scope() -> None:
    res = subprocess.run([str(SCRIPT), "--help"], capture_output=True, text=True)
    assert res.returncode == 0
    assert "--purge-agent-settings" in res.stdout
    assert "--remove-mdm-tools" in res.stdout


def test_positional_runner_args_and_empty_params() -> None:
    res = subprocess.run(
        [str(SCRIPT), "/", "ip-10-0-0-1", "alice", "", "--help"],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0
    assert "Usage:" in res.stdout


def test_user_rejects_option_token() -> None:
    for args in (
        ["--user", "--dry-run"],
        ["--user=--dry-run"],
        ["--user --dry-run"],
    ):
        res = subprocess.run([str(SCRIPT), *args], capture_output=True, text=True)
        assert res.returncode == 2, args


def test_user_equals_and_single_slot_parsing() -> None:
    res = _run_sourced(
        'parse_args / host alice "--user bob" --user=carol; printf "%s" "${users[*]}"'
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout == "bob carol"


def test_conflicting_user_and_all_users_rejected() -> None:
    res = subprocess.run(
        [str(SCRIPT), "--user", "alice", "--all-users"],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 2
    assert "not both" in res.stderr


def test_unknown_option_rejected() -> None:
    res = subprocess.run([str(SCRIPT), "--nonsense"], capture_output=True, text=True)
    assert res.returncode == 2
    assert "Unknown option" in res.stderr


def test_non_root_rejected() -> None:
    if os.geteuid() == 0:
        pytest.skip("running as root")
    res = subprocess.run([str(SCRIPT), "--dry-run"], capture_output=True, text=True)
    assert res.returncode == 1
    assert "root" in res.stderr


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

    # Symlinked and non-regular rc files are left untouched with no failure.
    real_rc = tmp_path / "real-zshrc"
    real_rc.write_text("# BEGIN unity-gateway\nx\n# END unity-gateway\n")
    linked_rc = tmp_path / "linked-zshrc"
    linked_rc.symlink_to(real_rc)
    dir_rc = tmp_path / "rcdir"
    dir_rc.mkdir()
    res = _run_sourced(
        f"dry_run=0; strip_rc_block {shlex.quote(str(linked_rc))} "
        f"{shlex.quote(str(dir_rc))}; echo failures=$failures"
    )
    assert res.returncode == 0
    assert "failures=0" in res.stdout
    assert real_rc.read_text().startswith("# BEGIN unity-gateway")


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


def test_list_local_users_filters_uids_and_system_accounts(tmp_path: Path) -> None:
    mocks = tmp_path / "mocks"
    mocks.mkdir()
    users_file = tmp_path / "users"
    users_file.write_text(
        "alice:x:502:502::/home/alice:/bin/bash\n"
        "sysuser:x:120:120::/home/sysuser:/usr/sbin/nologin\n"
        "just_under:x:499:499::/home/just_under:/bin/bash\n"
        "at_limit:x:500:500::/home/at_limit:/bin/bash\n"
        "nobody:x:65534:65534:nobody:/nonexistent:/usr/sbin/nologin\n"
        "nfsnobody:x:65534:65534:nfsnobody:/nonexistent:/usr/sbin/nologin\n"
        "bob:x:503:503::/home/bob:/bin/bash\n"
    )
    _executable(mocks / "getent", 'cat "$UG_USERS_FILE"\n')
    res = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH; list_local_users",
        extra_env={"UG_USERS_FILE": str(users_file)},
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == ["alice", "at_limit", "bob"]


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

    # Group-writable 775 is rejected.
    _executable(mocks / "stat", "printf '0 775\\n'\n")
    bad_mode = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH; trusted_binary {shlex.quote(str(target))}"
    )
    assert bad_mode.returncode != 0

    # Non-root owner is rejected.
    _executable(mocks / "stat", "printf '1000 755\\n'\n")
    bad_owner = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH; trusted_directory {shlex.quote(str(target.parent))}"
    )
    assert bad_owner.returncode != 0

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


def test_linked_parent_detects_ancestor_symlinks(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "linked"
    link_dir.symlink_to(real_dir)
    home = link_dir / "alice"
    ok_home = tmp_path / "plain/alice"
    ok_home.mkdir(parents=True)
    res = _run_sourced(
        f"linked_parent {shlex.quote(str(home))} && echo linked; "
        f"linked_parent {shlex.quote(str(ok_home))} || echo plain"
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout == "linked\nplain\n"


def test_remove_blocks_linked_parent_and_records_failure_on_rm_error(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    target = real_dir / "keep.txt"
    target.write_text("keep")
    link_dir = tmp_path / "linked"
    link_dir.symlink_to(real_dir)

    res = _run_sourced(f"remove {shlex.quote(str(link_dir / 'keep.txt'))}; echo failures=$failures")
    assert res.returncode == 0
    assert "linked parent" in res.stderr
    assert "failures=1" in res.stdout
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


def test_policy_file_has_ug_ref_patterns(tmp_path: Path) -> None:
    announcement = tmp_path / "requirements.toml"
    announcement.write_text('motd = "See unity-gateway docs"\n')
    assert _run_sourced(f"policy_file_has_ug_ref {shlex.quote(str(announcement))}").returncode != 0
    local_ug_policy = tmp_path / "local-ug.toml"
    local_ug_policy.write_text('command = "/usr/local/bin/ug auth-token"\n')
    assert (
        _run_sourced(f"policy_file_has_ug_ref {shlex.quote(str(local_ug_policy))}").returncode == 0
    )
    # Linked policy files cannot be trusted as non-UG; treated conservatively as a reference.
    linked_policy = tmp_path / "linked-policy.toml"
    linked_policy.symlink_to(announcement)
    assert _run_sourced(f"policy_file_has_ug_ref {shlex.quote(str(linked_policy))}").returncode == 0


def test_strip_ug_copilot_inference_url_removes_only_ugs_own_url(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".ucode").mkdir(parents=True)
    config = home / ".ucode" / "background-service.json"
    config.write_text('{"port": 24680, "listeners": {"copilot-seat-relay": {"args": {}}}}')
    settings = tmp_path / "managed-settings.json"

    def strip(dry: int = 0) -> subprocess.CompletedProcess[str]:
        return _run_sourced(
            f"dry_run={dry}; copilot_managed_settings={shlex.quote(str(settings))}; "
            f"strip_ug_copilot_inference_url {shlex.quote(str(home))}; echo failures=$failures"
        )

    ours = '{"copilotInferenceUrl": "http://127.0.0.1:24680/copilot-seat-relay", "model": "auto"}'
    settings.write_text(ours)
    dry = strip(dry=1)
    assert "[dry run]" in dry.stdout and settings.read_text() == ours
    assert "failures=0" in strip().stdout
    assert json.loads(settings.read_text()) == {"model": "auto"}

    # An earlier relay's URL, below the path secret it saved.
    config.write_text(
        '{"port": 24680, "listeners": {"copilot-app-relay": {"args": {"secret": "s3cret"}}}}'
    )
    settings.write_text('{"copilotInferenceUrl": "http://127.0.0.1:24680/s3cret"}')
    strip()
    assert not settings.exists()

    # Saved by an earlier ug under the service's old name.
    config.rename(config.with_name("login-service.json"))
    settings.write_text('{"copilotInferenceUrl": "http://127.0.0.1:24680/s3cret"}')
    strip()
    assert not settings.exists()

    foreign = '{"copilotInferenceUrl": "https://gateway.example.com/copilot"}'
    settings.write_text(foreign)
    strip()
    assert settings.read_text() == foreign


def test_sandboxed_clean_uninstall_all_users(sandbox: dict[str, object]) -> None:
    """A clean uninstall reverts users and machine settings, strips rc files, and exits 0."""
    root = sandbox["root"]
    alice_home = root / "home/alice"
    (alice_home / ".ucode").mkdir(parents=True)
    (alice_home / ".ucode/state.json").write_text("{}")
    (alice_home / ".claude").mkdir()
    (alice_home / ".claude/ucode-settings.json").write_text("{}")
    (alice_home / ".claude/settings.json").write_text("user-authored")
    (alice_home / ".codex").mkdir()
    (alice_home / ".codex/ucode.config.toml").write_text("ug")
    (alice_home / ".codex/config.toml").write_text("user")
    units_dir = alice_home / ".config/systemd/user"
    units_dir.mkdir(parents=True)
    (units_dir / "ug-background.service").write_text("[Unit]\n")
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
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    _fake_ug(ug_target, root)
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)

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
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    _fake_ug(ug_target, root)
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)

    res = _run_main(
        sandbox,
        args="--user alice",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(revert_rc=1),
    )
    assert res.returncode == 1
    assert "keeping ~/.ucode recovery state" in res.stderr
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
    assert "Leaving shared policy file" in res.stderr
    assert "No trusted machine ug found" in res.stderr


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
    (units_dir / "ug-background.service").write_text("[Unit]\n")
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
        body="trusted_binary() { return 1; }\n" + _stub_user_command_with_path(mocks, revert_rc=1),
    )
    assert purge.returncode == 0, purge.stderr
    assert marker.exists(), "code --uninstall-extension must run before extension dir sweep"
    assert not (alice_home / ".codex/config.toml").exists()
    assert not ext_dir.exists()
    assert not (units_dir / "ug-background.service").exists()
    assert not managed_claude.exists()
    assert not generated_codex.exists()
    assert non_ug_codex.exists()
    assert not ug_bin.exists()
    assert foreign_ucode.exists()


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
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    _fake_ug(ug_target, root)
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)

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


def test_sandboxed_unselected_user_with_ucode_retains_runtime(
    sandbox: dict[str, object],
) -> None:
    """When only one user is selected via --user, another user's ~/.ucode keeps the ug runtime."""
    root = sandbox["root"]
    alice_home = root / "home/alice"
    alice_home.mkdir(parents=True)
    other_home = root / "home/otheruser"
    (other_home / ".ucode").mkdir(parents=True)
    (other_home / ".ucode/state.json").write_text("{}")
    _set_users(
        sandbox,
        [("alice", 502, str(alice_home)), ("otheruser", 504, str(other_home))],
    )
    _install_id(sandbox["mocks"], {"alice": 502, "otheruser": 504})  # type: ignore[arg-type]
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    _fake_ug(ug_target, root)
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)

    res = _run_main(
        sandbox,
        args="--user alice",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(),
    )
    assert res.returncode == 1
    assert ug_bin.is_symlink() and ug_bin.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()
    assert "Unselected user profile" in res.stderr


def test_sandboxed_sudo_user_defaults_to_invoking_user(sandbox: dict[str, object]) -> None:
    """Without --user/--all-users, SUDO_USER selects only that user's profile."""
    root = sandbox["root"]
    alice_home = root / "home/alice"
    (alice_home / ".ucode").mkdir(parents=True)
    bob_home = root / "home/bob"
    bob_home.mkdir()
    _set_users(sandbox, [("alice", 502, str(alice_home)), ("bob", 503, str(bob_home))])
    _install_id(sandbox["mocks"], {"alice": 502, "bob": 503})  # type: ignore[arg-type]
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    _fake_ug(ug_target, root)
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)

    res = _run_main(
        sandbox,
        args="",
        env={"SUDO_USER": "alice"},
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(),
    )
    assert res.returncode == 0, res.stderr
    assert not (alice_home / ".ucode").exists()
    assert bob_home.exists()
    assert not ug_bin.exists()


def test_sandboxed_all_users_clean_account_with_root_ug_exits_zero(
    sandbox: dict[str, object],
) -> None:
    """Under --all-users with machine ug present, a user who never used ug does not fail."""
    root = sandbox["root"]
    bob_home = root / "home/bob"
    bob_home.mkdir(parents=True)
    _set_users(sandbox, [("bob", 503, str(bob_home))])
    _install_id(sandbox["mocks"], {"bob": 503})  # type: ignore[arg-type]
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    _fake_ug(ug_target, root)
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)

    res = _run_main(
        sandbox,
        args="--all-users",
        body=_trusted_binaries(ug_bin) + "\n" + _stub_user_command(),
    )
    assert res.returncode == 0, res.stderr
    assert not ug_bin.exists()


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
    rerun = _run_main(
        sandbox, args="", body="trusted_binary() { return 1; }\n" + _stub_user_command()
    )
    assert rerun.returncode == 0, rerun.stderr
    assert foreign_note.exists()


def test_sandboxed_explicit_unknown_user_fails(sandbox: dict[str, object]) -> None:
    """Explicitly passing an unresolvable --user exits nonzero."""
    _set_users(sandbox, [])
    _install_id(sandbox["mocks"], {})  # type: ignore[arg-type]
    res = _run_main(sandbox, args="--user nonexistent", body="trusted_binary() { return 1; }")
    assert res.returncode == 1
    assert "Cannot resolve a real home for nonexistent" in res.stderr


def test_sandboxed_symlinked_home_and_linked_parent_are_refused(
    sandbox: dict[str, object],
) -> None:
    """A symlinked home directory or a linked parent path cannot be selected for cleanup."""
    root = sandbox["root"]
    # carol's home is itself a symlink; alice's home is a real directory reached through
    # a symlinked parent path.
    real_homes = root / "home/real-homes"
    real_homes.mkdir(parents=True)
    (real_homes / "carol-real").mkdir()
    linked_parent_dir = root / "linked-homes"
    linked_parent_dir.mkdir()
    (linked_parent_dir / "gateway").symlink_to(real_homes)
    alice_home = linked_parent_dir / "gateway/alice"
    alice_home.mkdir()
    carol_home = root / "home/carol"
    carol_home.symlink_to(real_homes / "carol-real")
    _set_users(
        sandbox,
        [("alice", 502, str(alice_home)), ("carol", 505, str(carol_home))],
    )
    _install_id(sandbox["mocks"], {"alice": 502, "carol": 505})  # type: ignore[arg-type]

    for user in ("alice", "carol"):
        res = _run_main(sandbox, args=f"--user {user}", body="trusted_binary() { return 1; }")
        assert res.returncode == 1, user
        assert "Cannot resolve a real home" in res.stderr
    assert (real_homes / "carol-real").exists()
    assert alice_home.exists()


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
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    _fake_ug(ug_target, root)
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)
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
    assert "alongside non-UG admin policy" in purge.stderr


def test_sandboxed_user_switching_uses_runuser_for_user_privileges(
    sandbox: dict[str, object],
) -> None:
    """Per-user revert and cleanup run through runuser -u <user> -- env -i with the user's HOME."""
    root = sandbox["root"]
    alice_home = root / "home/alice"
    (alice_home / ".ucode").mkdir(parents=True)
    (alice_home / ".ucode/state.json").write_text("{}")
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
    log = sandbox["runuser_log"].read_text().splitlines()  # type: ignore[attr-defined]
    assert "-u" in log and "alice" in log and "--" in log
    assert "/usr/bin/env" in log and "-i" in log
    assert f"HOME={alice_home}" in log
    assert "USER=alice" in log and "LOGNAME=alice" in log
    assert "ug revert" in " ".join(log)
    assert "bob" not in log
    # Both the machine revert (HOME=/root) and alice's user revert ran; bob's did not.
    assert (root / "root/.ug-revert-ran").exists()
    assert (alice_home / ".ug-revert-ran").exists()
    assert not (bob_home / ".ug-revert-ran").exists()
    # Alice's UG state was removed under her own privileges, and the runtime is gone.
    assert not (alice_home / ".ucode").exists()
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


def test_sandboxed_default_run_preserves_companions_and_records_witness(
    sandbox: dict[str, object],
) -> None:
    """Without --remove-mdm-tools, Node and npm companions stay and a follow-up witness is kept."""
    setup = _mdm_tools_sandbox(sandbox)
    root, prefix, bin_dir = setup["root"], setup["prefix"], setup["bin_dir"]
    ug_target = prefix / "tools/unity-gateway/bin/ug"

    res = _run_main(
        sandbox,
        args="--user alice",
        body=_trusted_binaries(ug_target) + "\n" + _stub_user_command(),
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
    _fake_ug(ug_target, root)  # the tools tree was removed; re-arm the machine ug
    (bin_dir / "ug").symlink_to(ug_target)
    trusted = _trusted_binaries(
        ug_target, bin_dir / "node", bin_dir / "npm", bin_dir / "claude", bin_dir / "codex"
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


def test_sandboxed_remove_mdm_tools_keeps_node_for_foreign_npm_packages(
    sandbox: dict[str, object],
) -> None:
    """A foreign global npm package keeps the shared Node runtime and its symlinks."""
    setup = _mdm_tools_sandbox(sandbox)
    prefix, bin_dir = setup["prefix"], setup["bin_dir"]
    ug_target = prefix / "tools/unity-gateway/bin/ug"
    (setup["modules"] / "express").mkdir()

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
    assert (setup["modules"] / "express").exists()
    assert (prefix / "node").exists()
    for name in ("node", "npm", "npx"):
        assert (bin_dir / name).exists(), name
    assert "unrelated global npm packages" in res.stderr
    assert (bin_dir / "databricks").exists()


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
        body="trusted_binary() { return 1; }\n" + _stub_user_command(),
    )
    assert res.returncode == 0, res.stderr
    assert "Skipping --remove-mdm-tools: no MDM deployment found" in res.stderr


def test_uninstall_scripts_stay_aligned_with_ug_path_constants() -> None:
    """Verify the Linux script covers TOOL_SPECS, MCP clients, skill roots, and managed paths."""
    linux_src = SCRIPT.read_text()

    from ucode import background_service, config_io, managed_files, mcp, skills
    from ucode.agents import TOOL_SPECS
    from ucode.agents import codex as codex_agent
    from ucode.agents import cursor as cursor_agent
    from ucode.agents.desktop import claude as desktop_claude

    def _posix_path(p: Path) -> str:
        s = str(p)
        anchor = "/etc/"
        if anchor in s:
            return anchor + s.split(anchor, 1)[1]
        return s

    def _rel_home(p: Path) -> Path:
        for base in (config_io.APP_DIR.parent, Path.home()):
            if p.is_relative_to(base):
                return p.relative_to(base)
        raise AssertionError(f"Could not make {p} relative to home")

    # The managed copilotInferenceUrl names the background service, so the script takes it
    # out with the service. Only a URL ug wrote for the user's seat relay is removed.
    copilot_settings = managed_files.COPILOT_MANAGED_SETTINGS_PATHS[managed_files.OS.LINUX]
    assert str(copilot_settings) in linux_src
    assert "copilotInferenceUrl" in linux_src and background_service.config_path().name in linux_src
    assert '"copilot-seat-relay"' in linux_src or "'copilot-seat-relay'" in linux_src

    # Every agent registered in TOOL_SPECS whose config_path lives outside ~/.ucode must
    # appear in the Linux uninstall script so adding a new agent harness cannot silently drift.
    assert "$HOME/.ucode" in linux_src
    for tool, spec in TOOL_SPECS.items():
        rel = _rel_home(spec["config_path"])
        if rel.parts and rel.parts[0] in (".ucode", config_io.APP_DIR.name):
            continue
        posix_rel = rel.as_posix()
        assert posix_rel in linux_src, (
            f"Agent {tool!r} writes ~/{posix_rel} outside ~/.ucode, "
            "which is missing from scripts/uninstall/linux-uninstall.sh"
        )

    # Every MCP-only client outside TOOL_SPECS must also be covered by the Linux script.
    mcp_only_paths = {
        "cursor": _rel_home(cursor_agent.CURSOR_MCP_CONFIG_PATH),
    }
    uncovered_mcp = set(mcp.MCP_CLIENTS) - set(TOOL_SPECS) - set(mcp_only_paths)
    assert not uncovered_mcp, (
        f"New MCP client(s) {sorted(uncovered_mcp)} are not covered by the uninstall script; "
        "add their config paths to scripts/uninstall/linux-uninstall.sh"
    )
    for client, rel in mcp_only_paths.items():
        posix_rel = rel.as_posix()
        assert posix_rel in linux_src, (
            f"MCP client {client!r} path {posix_rel!r} missing from Linux uninstall script"
        )

    # Every skill root installed by UG must be covered in the purge list.
    for skill_root in (*skills._SKILL_ROOTS.values(), *skills._LEGACY_SKILL_ROOTS):
        assert skill_root in linux_src, (
            f"Skill root {skill_root!r} missing from Linux uninstall script"
        )

    assert "/etc/claude-code/managed-settings.json" in linux_src
    assert str(managed_files.CLAUDE_HEADER_MOD_ROOTS[managed_files.OS.LINUX]) in linux_src
    # The autouse conftest fixture redirects these constants under tmp_path; compare the
    # /etc-relative suffix they carry on a real machine.
    assert _posix_path(managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH) in linux_src
    assert _posix_path(managed_files.CODEX_SYSTEM_CONFIG_PATH) in linux_src
    assert str(managed_files._POSIX_PUBLISHED_AGENT_CONFIG_MARKER_PATH) in linux_src
    assert str(managed_files._POSIX_UNITY_GATEWAY_MANAGED_SETTINGS_PATH) in linux_src
    # Claude Desktop third-party profiles live under ~/.config on Linux.
    three_p = desktop_claude.claude_desktop_root_directory(platform="linux")
    assert three_p is not None and three_p.relative_to(Path.home()).as_posix() in linux_src
    # ug's background service and the per-feature services earlier versions installed.
    for service in (
        background_service.SERVICE,
        background_service.RENAMED_SERVICE,
        *background_service.LEGACY_SERVICES,
    ):
        assert f".config/systemd/user/{service.unit}" in linux_src
    assert codex_agent.MANAGED_MODEL_CATALOG_NAME in linux_src
