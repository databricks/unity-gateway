"""Component tests for scripts/uninstall/macos-uninstall.sh, never running as root."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts/uninstall/macos-uninstall.sh"
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell component tests")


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


def _rewrite_for_sandbox(source: str, root: Path) -> str:
    """Redirect absolute macOS system paths to a temp sandbox without touching $HOME or /private."""
    out_lines = []
    for line in source.splitlines(keepends=True):
        # Leave remove()'s macOS /etc/* and /var/* canonicalization arms untouched.
        if "/etc/*)" in line or "/var/*)" in line:
            out_lines.append(line)
            continue
        rewritten = re.sub(
            r"(?<![\w$}])(/Users/|/Library/|/etc/|/var/root|/usr/local/)",
            lambda m: str(root) + m.group(1),
            line,
        )
        out_lines.append(rewritten)
    return "".join(out_lines)


@pytest.fixture
def sandbox(tmp_path: Path) -> dict[str, Path]:
    root = tmp_path / "fs"
    root.mkdir()
    mocks = tmp_path / "mocks"
    mocks.mkdir()
    test_script = tmp_path / "macos-uninstall-sandbox.sh"
    test_script.write_text(_rewrite_for_sandbox(SCRIPT.read_text(), root))
    test_script.chmod(0o755)
    _executable(mocks / "launchctl", "exit 1\n")
    _executable(mocks / "pkgutil", "exit 1\n")
    _executable(mocks / "plutil", "exit 1\n")
    _executable(mocks / "dscl", "exit 1\n")
    return {"root": root, "mocks": mocks, "script": test_script}


def test_syntax_check() -> None:
    res = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_help_describes_purge_scope() -> None:
    res = subprocess.run([str(SCRIPT), "--help"], capture_output=True, text=True)
    assert res.returncode == 0
    assert "--purge-agent-settings" in res.stdout


def test_jamf_positional_args_and_empty_params() -> None:
    res = subprocess.run(
        [str(SCRIPT), "/", "MacBook-Pro", "alice", "", "--help"],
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


def test_user_equals_and_jamf_single_slot_parsing() -> None:
    res = _run_sourced(
        'parse_args / MacBook alice "--user bob" --user=carol; printf "%s" "${users[*]}"'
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


def test_non_root_rejected() -> None:
    if os.geteuid() == 0:
        pytest.skip("running as root")
    res = subprocess.run([str(SCRIPT), "--dry-run"], capture_output=True, text=True)
    assert res.returncode == 1
    assert "root" in res.stderr


def test_strip_rc_block_valid_dry_run_and_malformed(tmp_path: Path) -> None:
    rc = tmp_path / "zshrc"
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


def test_resolve_user_home_handles_spaces(tmp_path: Path) -> None:
    mocks = tmp_path / "mocks"
    mocks.mkdir()
    _executable(
        mocks / "dscacheutil",
        "printf 'name: jane\\ndir: /Users/Jane Doe\\nshell: /bin/zsh\\n'\n",
    )
    res = _run_sourced(
        f'PATH={shlex.quote(str(mocks))}:$PATH; printf "[%s]" "$(resolve_user_home jane)"'
    )
    assert res.returncode == 0
    assert res.stdout == "[/Users/Jane Doe]"


def test_trusted_binary_rejects_writable_and_accepts_root_owned(tmp_path: Path) -> None:
    mocks = tmp_path / "mocks"
    mocks.mkdir()
    target = tmp_path / "bin/ug"
    target.parent.mkdir()
    _executable(target, "exit 0\n")

    # Root-owned 755 passes.
    _executable(mocks / "stat", "printf '0 755\\n'\n")
    ok = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH; trusted_binary {shlex.quote(str(target))}"
    )
    assert ok.returncode == 0

    # Group-writable 775 is rejected.
    _executable(mocks / "stat", "printf '0 775\\n'\n")
    bad_mode = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH; trusted_binary {shlex.quote(str(target))}"
    )
    assert bad_mode.returncode != 0

    # Non-root owner is rejected.
    _executable(mocks / "stat", "printf '501 755\\n'\n")
    bad_owner = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH; trusted_binary {shlex.quote(str(target))}"
    )
    assert bad_owner.returncode != 0

    # Writable unresolved intermediate symlink ancestor is rejected even if resolved target is 755.
    writable_dir = tmp_path / "writable"
    writable_dir.mkdir()
    link_dir = writable_dir / "link_to_bin"
    link_dir.symlink_to(target.parent)
    _executable(
        mocks / "stat",
        f'if [ "$3" = {shlex.quote(str(writable_dir))} ]; then printf "0 777\\n"; else printf "0 755\\n"; fi\n',
    )
    bad_ancestor = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH; trusted_binary {shlex.quote(str(link_dir / 'ug'))}"
    )
    assert bad_ancestor.returncode != 0

    # macOS extended ACL granting non-root write access is rejected by acl_safe.
    _executable(mocks / "uname", "printf 'Darwin\\n'\n")
    _executable(
        mocks / "ls",
        "printf -- '-rwxr-xr-x+ 1 root wheel 0 Jan 1 00:00 ug\\n 0: user:alice allow write\\n'\n",
    )
    bad_acl = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH; acl_safe {shlex.quote(str(target))}"
    )
    assert bad_acl.returncode != 0
    _executable(
        mocks / "ls",
        "printf -- '-rwxr-xr-x+ 1 root wheel 0 Jan 1 00:00 ug\\n 0: group:everyone allow read,execute\\n'\n",
    )
    ok_acl = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH; acl_safe {shlex.quote(str(target))}"
    )
    assert ok_acl.returncode == 0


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


def test_desktop_mcp_cleanup_preserves_other_servers_settings_and_mode(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config = home / "Library/Application Support/Claude/claude_desktop_config.json"
    config.parent.mkdir(parents=True)
    kept = {
        "personal": {"command": "/opt/personal", "args": ["serve"]},
        "handwritten": {"command": "/opt/python", "args": ["mcp-proxy"]},
        "other-ug-command": {"command": "/opt/ug", "args": ["auth-token"]},
        "wrong-args-type": {"command": "/opt/ug", "args": "mcp-proxy"},
        "similar-name": {"command": "/opt/ug-helper", "args": ["mcp-proxy"]},
    }
    owned = {
        f"managed-{index}": {"command": command, "args": ["mcp-proxy", "--url", "https://ws/mcp"]}
        for index, command in enumerate(
            ["/opt/ug", "/opt/ucode", "/opt/UG.EXE", r"C:\tools\UCODE.CMD", "ug.bat"]
        )
    }
    preferences = {"theme": "dark", "folders": ["one"], "empty": []}
    config.write_text(json.dumps({"mcpServers": {**kept, **owned}, "preferences": preferences}))
    config.chmod(0o640)
    before = config.stat()
    result = _run_sourced(f"strip_ug_claude_desktop_mcp {shlex.quote(str(home))}")
    assert result.returncode == 0, result.stderr
    assert json.loads(config.read_text()) == {"mcpServers": kept, "preferences": preferences}
    assert config.stat().st_mode == before.st_mode
    assert config.stat().st_uid == before.st_uid
    assert set(config.parent.iterdir()) == {config}
    unchanged = config.read_bytes()
    result = _run_sourced(f"strip_ug_claude_desktop_mcp {shlex.quote(str(home))}")
    assert result.returncode == 0, result.stderr
    assert config.read_bytes() == unchanged


@pytest.mark.parametrize(
    "contents",
    [
        '{"mcpServers":',
        "[]",
        '[{"mcpServers": {}}]',
        '{"mcpServers": []}',
        '{"mcpServers": null}',
        '{"preferences": {"value": NaN}}',
        '{"preferences": {"value": Infinity}}',
        '{"preferences": {"value": -Infinity}}',
        '{"preferences": {"value": 1e999}}',
    ],
)
def test_desktop_mcp_cleanup_keeps_invalid_config_and_continues(
    tmp_path: Path, contents: str
) -> None:
    config = tmp_path / "Library/Application Support/Claude/claude_desktop_config.json"
    config.parent.mkdir(parents=True)
    config.write_text(contents)
    result = _run_sourced(
        f"strip_ug_claude_desktop_mcp {shlex.quote(str(tmp_path))}\n"
        'printf "continued failures=%s" "$failures"'
    )
    assert result.returncode == 0
    assert result.stderr
    assert "continued failures=0" in result.stdout
    assert config.read_bytes() == contents.encode()


def test_desktop_mcp_cleanup_dry_run_keeps_config(tmp_path: Path) -> None:
    config = tmp_path / "Library/Application Support/Claude/claude_desktop_config.json"
    config.parent.mkdir(parents=True)
    contents = '{ "mcpServers": {"ug-proxy": {"command": "/opt/ug", "args": ["mcp-proxy"]}} }'
    config.write_text(contents)
    result = _run_sourced(f"strip_ug_claude_desktop_mcp {shlex.quote(str(tmp_path))} 1")
    assert result.returncode == 0, result.stderr
    assert "ug-proxy" in result.stdout
    assert config.read_bytes() == contents.encode()
    assert set(config.parent.iterdir()) == {config}


def test_desktop_mcp_cleanup_missing_file_is_noop(tmp_path: Path) -> None:
    home = tmp_path / "missing-home"
    result = _run_sourced(f"strip_ug_claude_desktop_mcp {shlex.quote(str(home))}")
    assert result.returncode == 0, result.stderr
    assert not home.exists()


def test_desktop_mcp_cleanup_without_python_warns_and_keeps_config(tmp_path: Path) -> None:
    config = tmp_path / "Library/Application Support/Claude/claude_desktop_config.json"
    config.parent.mkdir(parents=True)
    contents = '{"mcpServers": {"owned": {"command": "ug", "args": ["mcp-proxy"]}}}'
    config.write_text(contents)
    result = _run_sourced(
        f"PATH=/no-python strip_ug_claude_desktop_mcp {shlex.quote(str(tmp_path))}"
    )
    assert result.returncode == 0
    assert result.stderr
    assert config.read_bytes() == contents.encode()


def test_desktop_mcp_cleanup_keeps_empty_servers_object(tmp_path: Path) -> None:
    config = tmp_path / "Library/Application Support/Claude/claude_desktop_config.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"mcpServers": {"owned": {"command": "ug", "args": ["mcp-proxy"]}}}')
    result = _run_sourced(f"strip_ug_claude_desktop_mcp {shlex.quote(str(tmp_path))}")
    assert result.returncode == 0, result.stderr
    assert json.loads(config.read_text()) == {"mcpServers": {}}


def test_desktop_mcp_cleanup_accepts_bom(tmp_path: Path) -> None:
    config = tmp_path / "Library/Application Support/Claude/claude_desktop_config.json"
    config.parent.mkdir(parents=True)
    config.write_bytes(
        b'\xef\xbb\xbf{"mcpServers": {"owned": {"command": "ug", "args": ["mcp-proxy"]}}, "preferences": {"theme": "dark"}}'
    )
    result = _run_sourced(f"strip_ug_claude_desktop_mcp {shlex.quote(str(tmp_path))}")
    assert result.returncode == 0, result.stderr
    assert not config.read_bytes().startswith(b"\xef\xbb\xbf")
    assert json.loads(config.read_text()) == {"mcpServers": {}, "preferences": {"theme": "dark"}}


def test_desktop_mcp_cleanup_keeps_symlink(tmp_path: Path) -> None:
    config = tmp_path / "Library/Application Support/Claude/claude_desktop_config.json"
    config.parent.mkdir(parents=True)
    target = tmp_path / "real-config.json"
    original = '{"mcpServers": {"owned": {"command": "ug", "args": ["mcp-proxy"]}}}'
    target.write_text(original)
    config.symlink_to(target)
    result = _run_sourced(f"strip_ug_claude_desktop_mcp {shlex.quote(str(tmp_path))}")
    assert result.returncode == 0
    assert result.stderr
    assert config.is_symlink()
    assert target.read_text() == original


def test_desktop_mcp_cleanup_respects_ug_lock(tmp_path: Path) -> None:
    from ucode.os_compatibility.file_lock_cross_os import (
        acquire_exclusive_file_lock,
        release_file_lock,
    )

    config = tmp_path / "Library/Application Support/Claude/claude_desktop_config.json"
    config.parent.mkdir(parents=True)
    original = '{"mcpServers": {"owned": {"command": "ug", "args": ["mcp-proxy"]}}}'
    config.write_text(original)
    lock_path = tmp_path / ".ucode/claude-desktop-mcp.lock"
    lock_path.parent.mkdir(exist_ok=True)
    with lock_path.open("a+b") as lock:
        acquire_exclusive_file_lock(lock, timeout=1)
        try:
            result = subprocess.run(
                [
                    "/bin/bash",
                    "-euo",
                    "pipefail",
                    "-c",
                    f"source {shlex.quote(str(SCRIPT))}\nstrip_ug_claude_desktop_mcp {shlex.quote(str(tmp_path))}",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
        finally:
            release_file_lock(lock)
    assert result.returncode == 0
    assert result.stderr
    assert config.read_text() == original


def test_desktop_mcp_cleanup_keeps_concurrent_desktop_write(tmp_path: Path) -> None:
    config = tmp_path / "Library/Application Support/Claude/claude_desktop_config.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"mcpServers": {"owned": {"command": "ug", "args": ["mcp-proxy"]}}}')
    replacement = '{"preferences": {"theme": "Desktop edit"}}'
    wrapper = tmp_path / "concurrent_desktop.py"
    wrapper.write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "source = sys.stdin.read()\nsys.argv = ['-', *sys.argv[3:]]\n"
        "original_dump = json.dump\n"
        "def concurrent_dump(*args, **kwargs):\n"
        "    original_dump(*args, **kwargs)\n"
        f"    Path(sys.argv[1]).write_text({replacement!r})\n"
        "json.dump = concurrent_dump\nexec(compile(source, '<uninstall>', 'exec'))\n"
    )
    mocks = tmp_path / "mocks"
    mocks.mkdir()
    _executable(
        mocks / "python3",
        f'exec {shlex.quote(sys.executable)} -I {shlex.quote(str(wrapper))} "$@"\n',
    )
    result = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH\nstrip_ug_claude_desktop_mcp {shlex.quote(str(tmp_path))}"
    )
    assert result.returncode == 0
    assert result.stderr
    assert config.read_text() == replacement
    assert set(config.parent.iterdir()) == {config}


def test_remove_owned_desktop_plist_checks_ownership(tmp_path: Path) -> None:
    mocks = tmp_path / "mocks"
    mocks.mkdir()
    owned_plist = tmp_path / "owned.plist"
    owned_plist.write_text("owned")
    foreign_plist = tmp_path / "foreign.plist"
    foreign_plist.write_text("foreign")
    corrupt_plist = tmp_path / "corrupt.plist"
    corrupt_plist.write_text("corrupt")
    expected_helper = tmp_path / "ug-desktop-helper"
    expected_helper.write_text("helper")
    owned_plugin = tmp_path / "owned-org-plugin"
    owned_plugin.mkdir()
    foreign_plugin = tmp_path / "foreign-org-plugin"
    foreign_plugin.mkdir()

    _executable(
        mocks / "plutil",
        f'if [ "$1" = -lint ]; then\n'
        f'  [ "$2" != {shlex.quote(str(corrupt_plist))} ]\n'
        "  exit $?\n"
        "fi\n"
        f'if [ "$6" = {shlex.quote(str(owned_plist))} ]; then\n'
        f'  printf "%s" {shlex.quote(str(expected_helper))}\n'
        "else\n"
        '  printf "/opt/other-mdm/helper"\n'
        "fi\n",
    )

    res_owned = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH\n"
        f"remove_owned_desktop_plist {shlex.quote(str(owned_plist))} "
        f"{shlex.quote(str(expected_helper))} {shlex.quote(str(owned_plugin))}\n"
    )
    assert res_owned.returncode == 0
    assert not owned_plist.exists()
    assert not owned_plugin.exists()

    # Foreign plist returns 2 so Desktop files stay untouched without blocking UG uninstall.
    res_foreign = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH\n"
        f"remove_owned_desktop_plist {shlex.quote(str(foreign_plist))} "
        f"{shlex.quote(str(expected_helper))} {shlex.quote(str(foreign_plugin))}\n"
    )
    assert res_foreign.returncode == 2
    assert foreign_plist.exists()
    assert foreign_plugin.exists()
    assert "does not belong to Unity Gateway" in res_foreign.stderr

    # Unparseable plist returns 1 so Desktop helpers and UG runtime are retained.
    res_corrupt = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH\n"
        f"remove_owned_desktop_plist {shlex.quote(str(corrupt_plist))} "
        f"{shlex.quote(str(expected_helper))} {shlex.quote(str(foreign_plugin))}\n"
    )
    assert res_corrupt.returncode == 1
    assert corrupt_plist.exists()

    # Immutable/undeletable owned plist returns 1 so Desktop helpers are NOT removed.
    sticky_plist = tmp_path / "owned.plist"
    sticky_plist.write_text("owned")
    sticky_plugin = tmp_path / "sticky-org-plugin"
    sticky_plugin.mkdir()
    _executable(mocks / "rm", "exit 1\n")
    res_sticky = _run_sourced(
        f"PATH={shlex.quote(str(mocks))}:$PATH\n"
        f"remove_owned_desktop_plist {shlex.quote(str(sticky_plist))} "
        f"{shlex.quote(str(expected_helper))} {shlex.quote(str(sticky_plugin))}\n"
    )
    assert res_sticky.returncode == 1
    assert sticky_plist.exists()
    assert sticky_plugin.exists()

    # Absent plist with an existing org-plugins/ug lacking UG plugin manifest (even with stale helper) is foreign (returns 2).
    absent_plist = tmp_path / "absent.plist"
    absent_helper = tmp_path / "absent-ug-helper"
    res_unowned_plugin = _run_sourced(
        f"remove_owned_desktop_plist {shlex.quote(str(absent_plist))} "
        f"{shlex.quote(str(absent_helper))} {shlex.quote(str(foreign_plugin))}\n"
    )
    assert res_unowned_plugin.returncode == 2
    assert foreign_plugin.exists()
    # Even when UG's helper exists and a generic version.json exists, a custom plugin without UG's plugin.json stays foreign.
    (foreign_plugin / "version.json").write_text('{"version":"1.0.0"}')
    res_custom_plugin = _run_sourced(
        f"remove_owned_desktop_plist {shlex.quote(str(absent_plist))} "
        f"{shlex.quote(str(expected_helper))} {shlex.quote(str(foreign_plugin))}\n"
    )
    assert res_custom_plugin.returncode == 2
    assert foreign_plugin.exists()


def test_sandboxed_user_failure_keeps_recovery_state_and_runtime(sandbox: dict[str, Path]) -> None:
    """One user failing ug revert keeps their ~/.ucode and ug runtime, exits nonzero, and does not trigger machine fallback."""
    root, mocks, test_script = sandbox["root"], sandbox["mocks"], sandbox["script"]
    alice_home = root / "Users/alice"
    (alice_home / ".ucode").mkdir(parents=True)
    (alice_home / ".ucode/state.json").write_text("{}")
    (alice_home / ".codex").mkdir(parents=True)
    (alice_home / ".codex/ucode.config.toml").write_text("ug")
    (alice_home / ".codex/config.toml").write_text("user")

    shared_claude = root / "Library/Application Support/ClaudeCode"
    shared_claude.mkdir(parents=True)
    (shared_claude / "managed-settings.json").write_text('{"admin": true}')
    (shared_claude / "ucode-plugins").mkdir()
    etc_ug = root / "etc/unitygateway"
    etc_ug.mkdir(parents=True)
    (etc_ug / "agents-state.json").write_text("{}")
    (etc_ug / "managed-settings.json").write_text("{}")
    (root / "var/root/.ucode").mkdir(parents=True)
    (root / "etc/codex").mkdir(parents=True)
    (root / "etc/codex/requirements.toml").write_text("admin = true\n")
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    ug_target.parent.mkdir(parents=True)
    _executable(ug_target, f"rm -f {shlex.quote(str(etc_ug / 'agents-state.json'))}\nexit 0\n")
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)

    _executable(
        mocks / "id", 'if [ "$1" = -u ] && [ "$#" -eq 1 ]; then echo 0; else echo 502; fi\n'
    )
    _executable(mocks / "dscacheutil", f"printf 'name: alice\\ndir: {alice_home}\\n'\n")

    snippet = f"""
source {shlex.quote(str(test_script))}
PATH={shlex.quote(str(mocks))}:$PATH
trusted_binary() {{ [ "$1" = {shlex.quote(str(ug_target))} ]; }}
user_command() {{
  local u=$1 h=$2; shift 2
  case "$*" in
    *"ug revert"*) return 1 ;;
    *"uv tool"*) return 0 ;;
    *) HOME="$h" "$@" ;;
  esac
}}
main --user alice
"""
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", snippet], capture_output=True, text=True
    )
    assert res.returncode == 1
    # Alice's ~/.ucode, sidecars, and the ug symlink + tools runtime are kept so she can retry ug revert.
    assert (alice_home / ".ucode/state.json").exists()
    assert ug_bin.is_symlink() and ug_bin.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()
    assert (alice_home / ".codex/ucode.config.toml").exists()
    assert (alice_home / ".codex/config.toml").exists()
    # Machine revert succeeded, so shared admin policy was NOT touched and /var/root/.ucode was cleaned.
    assert (shared_claude / "managed-settings.json").exists()
    assert (root / "etc/codex/requirements.toml").exists()
    assert not (root / "var/root/.ucode").exists()
    assert not (etc_ug / "agents-state.json").exists()


def test_sandboxed_machine_fallback_preserves_shared_policy_and_runtime(
    sandbox: dict[str, Path],
) -> None:
    """When machine revert cannot run, fallback keeps shared policy, agents-state.json, and ug runtime."""
    root, mocks, test_script = sandbox["root"], sandbox["mocks"], sandbox["script"]
    shared_claude = root / "Library/Application Support/ClaudeCode"
    shared_claude.mkdir(parents=True)
    (shared_claude / "managed-settings.json").write_text('{"admin": true}')
    (shared_claude / "ucode-plugins").mkdir()
    etc_ug = root / "etc/unitygateway"
    etc_ug.mkdir(parents=True)
    (etc_ug / "agents-state.json").write_text('{"version": 1}')
    (etc_ug / "managed-settings.json").write_text("{}")
    (root / "var/root/.ucode").mkdir(parents=True)
    (root / "var/root/.ucode/state.json").write_text("{}")
    (root / "etc/codex").mkdir(parents=True)
    (root / "etc/codex/requirements.toml").write_text("admin = true\n")
    (root / "etc/codex/ug-model-catalog.json").write_text("{}")
    (root / "usr/local/unity-gateway/tools").mkdir(parents=True)
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    _executable(ug_bin, "exit 1\n")

    _executable(mocks / "id", "echo 0\n")
    _executable(mocks / "stat", "echo root\n")

    snippet = f"""
source {shlex.quote(str(test_script))}
PATH={shlex.quote(str(mocks))}:$PATH
trusted_binary() {{ return 1; }}
main
"""
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", snippet], capture_output=True, text=True
    )
    assert res.returncode == 1
    # Shared policy files, their dependencies (plugins/catalog/policy), recovery state, and ug runtime are preserved.
    assert (shared_claude / "managed-settings.json").exists()
    assert (shared_claude / "ucode-plugins").exists()
    assert (root / "etc/codex/requirements.toml").exists()
    assert (root / "etc/codex/ug-model-catalog.json").exists()
    assert (etc_ug / "managed-settings.json").exists()
    assert (etc_ug / "agents-state.json").exists()
    assert (root / "var/root/.ucode/state.json").exists()
    assert ug_bin.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()
    assert "Leaving shared policy file" in res.stderr


def test_sandboxed_dry_run_and_purge_vscode_order(sandbox: dict[str, Path], tmp_path: Path) -> None:
    """Dry-run modifies nothing; purge invokes code CLI before deleting extension directories."""
    root, mocks, test_script = sandbox["root"], sandbox["mocks"], sandbox["script"]
    alice_home = root / "Users/alice"
    ext_dir = alice_home / ".vscode/extensions/databricks.unity-gateway-1.0.0"
    ext_dir.mkdir(parents=True)
    (alice_home / ".ucode").mkdir(parents=True)
    (alice_home / ".codex").mkdir(parents=True)
    (alice_home / ".codex/config.toml").write_text("user")
    desktop_config = alice_home / "Library/Application Support/Claude/claude_desktop_config.json"
    desktop_config.parent.mkdir(parents=True)
    desktop_kept = {
        "mcpServers": {"personal": {"command": "/opt/personal"}},
        "preferences": {"theme": "dark"},
    }
    desktop_before = json.dumps(
        {
            **desktop_kept,
            "mcpServers": {
                **desktop_kept["mcpServers"],
                "ug-proxy": {"command": "/opt/ug", "args": ["mcp-proxy"]},
            },
        }
    )
    desktop_config.write_text(desktop_before)
    shared_claude = root / "Library/Application Support/ClaudeCode"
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
    launch_dir = alice_home / "Library/LaunchAgents"
    launch_dir.mkdir(parents=True)
    launch_plists = [
        launch_dir / f"{label}.plist"
        for label in (
            "com.databricks.ug-background",
            "com.databricks.ug-login",
            "com.databricks.ug-codex-otel",
        )
    ]
    for launch_plist in launch_plists:
        launch_plist.write_text("<plist/>")
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    _executable(ug_bin, "exit 0\n")

    _executable(
        mocks / "id", 'if [ "$1" = -u ] && [ "$#" -eq 1 ]; then echo 0; else echo 502; fi\n'
    )
    _executable(mocks / "dscacheutil", f"printf 'name: alice\\ndir: {alice_home}\\n'\n")
    marker = tmp_path / "code_saw_ext"
    _executable(
        mocks / "code",
        f"if [ -d {shlex.quote(str(ext_dir))} ]; then touch {shlex.quote(str(marker))}; fi\nexit 0\n",
    )

    dry_snippet = f"""
source {shlex.quote(str(test_script))}
PATH={shlex.quote(str(mocks))}:$PATH
trusted_binary() {{ [ "$1" = {shlex.quote(str(ug_bin))} ]; }}
user_has_ug_command() {{ return 0; }}
main --dry-run --purge-agent-settings --user alice
"""
    dry = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", dry_snippet], capture_output=True, text=True
    )
    assert dry.returncode == 0, dry.stderr
    assert desktop_config.read_text() == desktop_before
    assert (alice_home / ".codex/config.toml").exists()
    assert (shared_claude / "managed-settings.json").exists()
    assert ext_dir.exists()
    assert not marker.exists()

    # Replace ug with a symlink into the MDM prefix so purge verifies ownership and removes it.
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    ug_target.parent.mkdir(parents=True)
    _executable(ug_target, "exit 0\n")
    ug_bin.unlink()
    ug_bin.symlink_to(ug_target)
    # Also place a non-MDM ucode binary to verify non-prefix files in /usr/local/bin are preserved.
    foreign_ucode = root / "usr/local/bin/ucode"
    _executable(foreign_ucode, "exit 0\n")

    purge_snippet = f"""
source {shlex.quote(str(test_script))}
PATH={shlex.quote(str(mocks))}:$PATH
trusted_binary() {{ return 1; }}
user_command() {{
  local u=$1 h=$2; shift 2
  case "$*" in
    *"ug revert"*) return 1 ;;
    *"uv tool"*) return 0 ;;
    *) HOME="$h" PATH="{mocks}:$PATH" "$@" ;;
  esac
}}
main --purge-agent-settings --skip-revert --user alice
"""
    purge = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", purge_snippet], capture_output=True, text=True
    )
    assert purge.returncode == 0, purge.stderr
    assert json.loads(desktop_config.read_text()) == desktop_kept
    assert marker.exists(), "code --uninstall-extension must run before extension dir sweep"
    assert not (alice_home / ".codex/config.toml").exists()
    assert not managed_claude.exists()
    assert not generated_codex.exists()
    assert non_ug_codex.exists()
    assert not any(launch_plist.exists() for launch_plist in launch_plists)
    assert not ext_dir.exists()
    assert not ug_bin.exists()
    assert foreign_ucode.exists()


def test_sandboxed_clean_machine_rerun_exits_zero_and_preserves_foreign_catalog(
    sandbox: dict[str, Path],
) -> None:
    """Repeated default run with no ug binary and no ug state exits 0 and preserves foreign catalog."""
    root, mocks, test_script = sandbox["root"], sandbox["mocks"], sandbox["script"]
    (root / "etc/codex").mkdir(parents=True)
    foreign_catalog = root / "etc/codex/ug-model-catalog.json"
    foreign_catalog.write_text('{"other": true}')
    _executable(mocks / "id", "echo 0\n")
    _executable(mocks / "stat", "echo root\n")

    snippet = f"""
source {shlex.quote(str(test_script))}
PATH={shlex.quote(str(mocks))}:$PATH
trusted_binary() {{ return 1; }}
main
"""
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", snippet], capture_output=True, text=True
    )
    assert res.returncode == 0, res.stderr
    assert foreign_catalog.exists()


def test_sandboxed_all_users_clean_account_with_root_ug_exits_zero(
    sandbox: dict[str, Path],
) -> None:
    """Under --all-users with machine ug present, a user who never used ug does not fail uninstall."""
    root, mocks, test_script = sandbox["root"], sandbox["mocks"], sandbox["script"]
    bob_home = root / "Users/bob"
    bob_home.mkdir(parents=True)
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    ug_target.parent.mkdir(parents=True)
    _executable(ug_target, "exit 0\n")
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)

    _executable(
        mocks / "id", 'if [ "$1" = -u ] && [ "$#" -eq 1 ]; then echo 0; else echo 503; fi\n'
    )
    _executable(mocks / "dscacheutil", f"printf 'name: bob\\ndir: {bob_home}\\n'\n")

    snippet = f"""
source {shlex.quote(str(test_script))}
PATH={shlex.quote(str(mocks))}:$PATH
trusted_binary() {{ [ "$1" = {shlex.quote(str(ug_bin))} ]; }}
user_command() {{
  local u=$1 h=$2; shift 2
  case "$*" in
    *"ug revert"*) return 1 ;;
    *"uv tool"*) return 0 ;;
    *) HOME="$h" "$@" ;;
  esac
}}
main --all-users
"""
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", snippet], capture_output=True, text=True
    )
    assert res.returncode == 0, res.stderr
    assert not ug_bin.exists()


def test_sandboxed_revert_exit_zero_with_remaining_agents_state_retains_runtime_and_preserves_admin_file(
    sandbox: dict[str, Path],
) -> None:
    """If ug revert exits 0 without removing agents-state.json, retain state/runtime; also preserve unowned Desktop files."""
    root, mocks, test_script = sandbox["root"], sandbox["mocks"], sandbox["script"]
    etc_ug = root / "etc/unitygateway"
    etc_ug.mkdir(parents=True)
    (etc_ug / "agents-state.json").write_text('{"version": 1}')
    desktop_dir = root / "Library/Application Support/UnityGateway/claude-desktop-mdm"
    desktop_dir.mkdir(parents=True)
    (desktop_dir / "ug").write_text("helper")
    admin_file = root / "Library/Application Support/UnityGateway/admin-note.txt"
    admin_file.write_text("keep me")
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    ug_target.parent.mkdir(parents=True)
    _executable(ug_target, "exit 0\n")
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)

    _executable(mocks / "id", "echo 0\n")
    _executable(mocks / "stat", "echo root\n")

    snippet = f"""
source {shlex.quote(str(test_script))}
PATH={shlex.quote(str(mocks))}:$PATH
trusted_binary() {{ [ "$1" = {shlex.quote(str(ug_target))} ]; }}
main
"""
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", snippet], capture_output=True, text=True
    )
    assert res.returncode == 1
    assert (etc_ug / "agents-state.json").exists()
    assert ug_bin.exists()
    # Known UG Desktop helper was removed, but unowned admin file in UnityGateway dir survived.
    assert not (desktop_dir / "ug").exists()
    assert admin_file.exists()

    # After removing agents-state.json and ug, a second default run with only admin-note.txt left exits 0.
    (etc_ug / "agents-state.json").unlink()
    ug_bin.unlink()
    (root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug").unlink()
    import shutil

    shutil.rmtree(root / "usr/local/unity-gateway/tools")
    rerun_snippet = f"""
source {shlex.quote(str(test_script))}
PATH={shlex.quote(str(mocks))}:$PATH
trusted_binary() {{ return 1; }}
main
"""
    rerun = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", rerun_snippet], capture_output=True, text=True
    )
    assert rerun.returncode == 0, rerun.stderr
    assert admin_file.exists()


def test_sandboxed_unselected_user_with_ucode_retains_runtime(
    sandbox: dict[str, Path],
) -> None:
    """When only one user is selected via --user, another user's ~/.ucode keeps the ug runtime."""
    root, mocks, test_script = sandbox["root"], sandbox["mocks"], sandbox["script"]
    alice_home = root / "Users/alice"
    alice_home.mkdir(parents=True)
    other_home = root / "Users/otheruser"
    (other_home / ".ucode").mkdir(parents=True)
    (other_home / ".ucode/state.json").write_text("{}")
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    ug_target.parent.mkdir(parents=True)
    _executable(ug_target, "exit 0\n")
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)

    _executable(
        mocks / "id",
        'if [ "$1" = -u ] && [ "$#" -eq 1 ]; then echo 0; elif [ "$2" = alice ]; then echo 502; elif [ "$2" = otheruser ]; then echo 504; else exit 1; fi\n',
    )
    _executable(
        mocks / "dscacheutil",
        f'if [ "$5" = alice ]; then printf "name: alice\\ndir: {alice_home}\\n"; else printf "name: otheruser\\ndir: {other_home}\\n"; fi\n',
    )
    _executable(mocks / "stat", "echo root\n")

    snippet = f"""
source {shlex.quote(str(test_script))}
PATH={shlex.quote(str(mocks))}:$PATH
trusted_binary() {{ [ "$1" = {shlex.quote(str(ug_target))} ]; }}
user_command() {{
  local u=$1 h=$2; shift 2
  case "$*" in
    *"ug revert"*) return 0 ;;
    *"uv tool"*) return 0 ;;
    *) HOME="$h" "$@" ;;
  esac
}}
main --user alice
"""
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", snippet], capture_output=True, text=True
    )
    assert res.returncode == 1
    assert ug_bin.is_symlink() and ug_bin.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()
    assert "Unselected user profile" in res.stderr


def test_sandboxed_explicit_unknown_user_fails(sandbox: dict[str, Path]) -> None:
    """Explicitly passing an unresolvable --user exits nonzero."""
    mocks, test_script = sandbox["mocks"], sandbox["script"]
    _executable(mocks / "id", 'if [ "$1" = -u ] && [ "$#" -eq 1 ]; then echo 0; else exit 1; fi\n')
    _executable(mocks / "dscacheutil", "exit 0\n")

    snippet = f"""
source {shlex.quote(str(test_script))}
PATH={shlex.quote(str(mocks))}:$PATH
trusted_binary() {{ return 1; }}
main --user nonexistent
"""
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", snippet], capture_output=True, text=True
    )
    assert res.returncode == 1
    assert "Cannot resolve a real home for nonexistent" in res.stderr


def test_sandboxed_zero_exit_revert_with_residual_policy_ref_retains_runtime(
    sandbox: dict[str, Path],
) -> None:
    """Zero-exit revert that leaves a UG reference in managed-settings.json without agents-state.json retains runtime."""
    root, mocks, test_script = sandbox["root"], sandbox["mocks"], sandbox["script"]
    shared_claude = root / "Library/Application Support/ClaudeCode"
    shared_claude.mkdir(parents=True)
    (shared_claude / "managed-settings.json").write_text(
        '{"extraKnownMarketplaces": {"ucode-plugins": {}}}'
    )
    (shared_claude / "ucode-plugins").mkdir()
    # Unrelated admin announcement mentioning "unity-gateway" must not false-match policy_file_has_ug_ref.
    announcement = root / "etc/codex/requirements.toml"
    announcement.parent.mkdir(parents=True)
    announcement.write_text('motd = "See unity-gateway docs"\n')
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    ug_target.parent.mkdir(parents=True)
    _executable(ug_target, "exit 0\n")
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)

    _executable(mocks / "id", "echo 0\n")
    _executable(mocks / "stat", "echo root\n")

    assert _run_sourced(f"policy_file_has_ug_ref {shlex.quote(str(announcement))}").returncode != 0
    local_ug_policy = root / "etc/codex/local-ug.toml"
    local_ug_policy.write_text('command = "/opt/homebrew/bin/ug auth-token"\n')
    assert (
        _run_sourced(f"policy_file_has_ug_ref {shlex.quote(str(local_ug_policy))}").returncode == 0
    )
    # Linked policy files cannot be trusted as non-UG; policy_file_has_ug_ref returns 0 conservatively.
    linked_policy = root / "etc/codex/linked-policy.toml"
    linked_policy.symlink_to(announcement)
    assert _run_sourced(f"policy_file_has_ug_ref {shlex.quote(str(linked_policy))}").returncode == 0

    snippet = f"""
source {shlex.quote(str(test_script))}
PATH={shlex.quote(str(mocks))}:$PATH
trusted_binary() {{ [ "$1" = {shlex.quote(str(ug_target))} ]; }}
main
"""
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", snippet], capture_output=True, text=True
    )
    assert res.returncode == 1
    assert ug_bin.is_symlink() and ug_bin.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()

    # Also verify under --purge-agent-settings: a merged policy NOT listed in agents-state.json
    # that still references UG retains both ucode-plugins and the runtime and exits 1.
    purge_snippet = f"""
source {shlex.quote(str(test_script))}
PATH={shlex.quote(str(mocks))}:$PATH
trusted_binary() {{ [ "$1" = {shlex.quote(str(ug_target))} ]; }}
main --purge-agent-settings
"""
    purge_res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", purge_snippet], capture_output=True, text=True
    )
    assert purge_res.returncode == 1
    assert ug_bin.is_symlink() and ug_bin.exists()
    assert (shared_claude / "managed-settings.json").exists()
    assert (shared_claude / "ucode-plugins").exists()


def test_sandboxed_sidecar_only_user_failure_retains_runtime(sandbox: dict[str, Path]) -> None:
    """A user with UG sidecars (no ~/.ucode) whose revert fails retains the runtime."""
    root, mocks, test_script = sandbox["root"], sandbox["mocks"], sandbox["script"]
    alice_home = root / "Users/alice"
    (alice_home / ".codex").mkdir(parents=True)
    (alice_home / ".codex/ucode.config.toml").write_text("ug = true\n")
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    ug_target.parent.mkdir(parents=True)
    _executable(ug_target, "exit 0\n")
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)

    _executable(
        mocks / "id", 'if [ "$1" = -u ] && [ "$#" -eq 1 ]; then echo 0; else echo 502; fi\n'
    )
    _executable(mocks / "dscacheutil", f"printf 'name: alice\\ndir: {alice_home}\\n'\n")

    snippet = f"""
source {shlex.quote(str(test_script))}
PATH={shlex.quote(str(mocks))}:$PATH
trusted_binary() {{ [ "$1" = {shlex.quote(str(ug_target))} ]; }}
user_command() {{
  local u=$1 h=$2; shift 2
  case "$*" in
    *"ug revert"*) return 1 ;;
    *"uv tool"*) return 0 ;;
    *) HOME="$h" "$@" ;;
  esac
}}
main --user alice
"""
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", snippet], capture_output=True, text=True
    )
    assert res.returncode == 1
    assert (alice_home / ".codex/ucode.config.toml").exists()
    assert ug_bin.is_symlink() and ug_bin.exists()
    assert (root / "usr/local/unity-gateway/tools").exists()


def test_sandboxed_foreign_desktop_policy_succeeds_and_preserves_foreign_files(
    sandbox: dict[str, Path],
) -> None:
    """An unrelated third-party Desktop plist is preserved while UG uninstall still succeeds (exit 0)."""
    root, mocks, test_script = sandbox["root"], sandbox["mocks"], sandbox["script"]
    prefs_dir = root / "Library/Managed Preferences"
    prefs_dir.mkdir(parents=True)
    foreign_plist = prefs_dir / "com.anthropic.claudefordesktop.plist"
    foreign_plist.write_text("foreign")
    foreign_plugin = root / "Library/Application Support/Claude/org-plugins/ug"
    foreign_plugin.mkdir(parents=True)
    (foreign_plugin / "custom.txt").write_text("keep")
    ug_target = root / "usr/local/unity-gateway/tools/unity-gateway/bin/ug"
    ug_target.parent.mkdir(parents=True)
    _executable(ug_target, "exit 0\n")
    (root / "usr/local/bin").mkdir(parents=True)
    ug_bin = root / "usr/local/bin/ug"
    ug_bin.symlink_to(ug_target)

    _executable(mocks / "id", "echo 0\n")
    _executable(mocks / "stat", "echo root\n")
    _executable(
        mocks / "plutil",
        'if [ "$1" = -lint ]; then exit 0; fi\nprintf "/opt/other-mdm/helper"\n',
    )

    snippet = f"""
source {shlex.quote(str(test_script))}
PATH={shlex.quote(str(mocks))}:$PATH
trusted_binary() {{ [ "$1" = {shlex.quote(str(ug_target))} ]; }}
main
"""
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", snippet], capture_output=True, text=True
    )
    assert res.returncode == 0, res.stderr
    assert foreign_plist.exists()
    assert (foreign_plugin / "custom.txt").exists()
    assert not ug_bin.exists()
    assert not (root / "usr/local/unity-gateway/tools").exists()


def test_uninstall_scripts_stay_aligned_with_ug_path_constants(monkeypatch) -> None:
    """Verify TOOL_SPECS, MCP_CLIENTS, skill roots, managed paths, and Desktop POLICY_NAMES stay aligned."""
    repo_root = Path(__file__).parent.parent
    macos_src = SCRIPT.read_text()
    win_src = (repo_root / "scripts/uninstall/windows-uninstall.ps1").read_text()

    from ucode import background_service, config_io, managed_files, mcp, skills
    from ucode.agents import TOOL_SPECS
    from ucode.agents import codex as codex_agent
    from ucode.agents import cursor as cursor_agent
    from ucode.agents import genie as genie_agent
    from ucode.agents.desktop import claude_desktop_mcp, mdm_windows

    def _posix_path(p: Path) -> str:
        s = str(p)
        for anchor in ("/etc/", "/Library/"):
            if anchor in s:
                return anchor + s.split(anchor, 1)[1]
        return s

    def _rel_home(p: Path) -> Path:
        for base in (config_io.APP_DIR.parent, Path.home()):
            if p.is_relative_to(base):
                return p.relative_to(base)
        raise AssertionError(f"Could not make {p} relative to home")

    # The managed copilotInferenceUrl names the background service, so both scripts take it out with it.
    copilot_settings = managed_files.COPILOT_MANAGED_SETTINGS_PATHS[managed_files.OS.MACOS]
    assert str(copilot_settings) in macos_src
    assert "GitHubCopilot\\managed-settings.json" in win_src
    for src in (macos_src, win_src):
        assert "copilotInferenceUrl" in src and background_service.config_path().name in src
        assert '"copilot-seat-relay"' in src or "'copilot-seat-relay'" in src

    # Every agent registered in TOOL_SPECS whose config_path lives outside ~/.ucode must appear
    # in both uninstall scripts so adding a new agent harness cannot silently drift.
    assert "$HOME/.ucode" in macos_src
    assert "'.ucode'" in win_src
    for tool, spec in TOOL_SPECS.items():
        rel = _rel_home(spec["config_path"])
        if rel.parts and rel.parts[0] in (".ucode", config_io.APP_DIR.name):
            continue
        posix_rel = rel.as_posix()
        win_rel = posix_rel.replace("/", "\\")
        assert posix_rel in macos_src, (
            f"Agent {tool!r} writes ~/{posix_rel} outside ~/.ucode, "
            "which is missing from scripts/uninstall/macos-uninstall.sh"
        )
        assert win_rel in win_src, (
            f"Agent {tool!r} writes %USERPROFILE%\\{win_rel} outside %USERPROFILE%\\.ucode, "
            "which is missing from scripts/uninstall/windows-uninstall.ps1"
        )

    # Every MCP-only client outside TOOL_SPECS must also be covered by both uninstall scripts.
    monkeypatch.delenv("GENIE_HOME", raising=False)
    mcp_only_paths = {
        "cursor": _rel_home(cursor_agent.CURSOR_MCP_CONFIG_PATH),
        "genie": _rel_home(genie_agent.config_path()),
    }
    monkeypatch.delenv("APPDATA", raising=False)
    desktop_mac = claude_desktop_mcp.config_path(home=Path.home(), platform="darwin")
    desktop_win = claude_desktop_mcp.config_path(home=Path.home(), platform="win32")
    mac_rel = desktop_mac.relative_to(Path.home()).as_posix()
    win_rel = (
        desktop_win.relative_to(Path.home() / "AppData" / "Roaming").as_posix().replace("/", "\\")
    )
    assert mac_rel in macos_src
    assert win_rel in win_src
    assert "[Environment]::GetFolderPath('ApplicationData')" in win_src
    assert "AppData\\Roaming\\Claude\\claude_desktop_config.json" not in win_src
    for delete_list in re.findall(r"for path in (.*?); do", macos_src, re.DOTALL):
        assert mac_rel not in delete_list
    for delete_list in re.findall(
        r"\$script:User(?:Sidecar|Purge)Files = @\((.*?)\n\)", win_src, re.DOTALL
    ):
        assert win_rel not in delete_list
    covered_mcp = set(mcp_only_paths) | {"claude-desktop"}
    uncovered_mcp = set(mcp.MCP_CLIENTS) - set(TOOL_SPECS) - covered_mcp
    assert not uncovered_mcp, (
        f"New MCP client(s) {sorted(uncovered_mcp)} are not covered by uninstall scripts; "
        "add their config paths to scripts/uninstall/{macos-uninstall.sh,windows-uninstall.ps1}"
    )
    for client, rel in mcp_only_paths.items():
        posix_rel = rel.as_posix()
        win_rel = posix_rel.replace("/", "\\")
        assert posix_rel in macos_src, (
            f"MCP client {client!r} path {posix_rel!r} missing from macOS script"
        )
        assert win_rel in win_src, (
            f"MCP client {client!r} path {win_rel!r} missing from Windows script"
        )

    # Every skill root installed by UG must be covered in both purge lists.
    for skill_root in (*skills._SKILL_ROOTS.values(), *skills._LEGACY_SKILL_ROOTS):
        assert skill_root in macos_src, (
            f"Skill root {skill_root!r} missing from macOS uninstall script"
        )
        assert skill_root.replace("/", "\\") in win_src, (
            f"Skill root {skill_root!r} missing from Windows uninstall script"
        )

    assert _posix_path(managed_files.CLAUDE_DESKTOP_POLICY_PATH) in macos_src
    assert _posix_path(managed_files.CODEX_SYSTEM_CONFIG_PATH) in macos_src
    assert _posix_path(managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH) in macos_src
    assert str(managed_files._POSIX_PUBLISHED_AGENT_CONFIG_MARKER_PATH) in macos_src
    assert str(managed_files._POSIX_UNITY_GATEWAY_MANAGED_SETTINGS_PATH) in macos_src
    # ug's background service and the per-feature services earlier versions installed.
    for service in (
        background_service.SERVICE,
        background_service.RENAMED_SERVICE,
        *background_service.LEGACY_SERVICES,
    ):
        assert f"Library/LaunchAgents/{service.label}.plist" in macos_src
        assert f" {service.label}" in macos_src
        assert f"'{service.label}'" in win_src
    assert codex_agent.MANAGED_MODEL_CATALOG_NAME in macos_src

    for win_path in (
        r"ClaudeCode\ucode-plugins",
        r"Claude\org-plugins\ug",
        r"UnityGateway\claude-desktop-mdm",
        r"OpenAI\Codex\requirements.toml",
        "runtime.py",
        "otel-headers.cmd",
        "ownership.json",
    ):
        assert win_path in win_src, win_path

    match = re.search(r"\$policyNames\s*=\s*@\((.*?)\)", win_src, re.DOTALL)
    assert match is not None
    ps_policy_names = set(re.findall(r"'([^']+)'", match.group(1)))
    assert ps_policy_names == set(mdm_windows.POLICY_NAMES)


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
