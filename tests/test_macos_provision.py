"""Run the Jamf script with redirected paths and stubbed installers, never as root."""

import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts/mdm/macos-provision.sh"
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell component tests")


def _executable(path, content):
    path.write_text("#!/bin/bash\nset -eu\n" + content)
    path.chmod(0o755)


@pytest.fixture
def provision(tmp_path):
    shared = tmp_path / "usr/local"
    bin_dir = shared / "bin"
    bin_dir.mkdir(parents=True)
    mocks = tmp_path / "mocks"
    mocks.mkdir()
    etc = tmp_path / "etc"
    etc.mkdir()
    for name in ("zshrc", "bashrc"):
        (etc / name).write_text("# existing settings\n")
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    for name in ("mkdir", "mktemp", "rm", "cat"):
        executable = shutil.which(name)
        assert executable is not None
        (mocks / name).symlink_to(executable)
    _executable(mocks / "xcode-select", "exit 0\n")
    _executable(bin_dir / "uv", 'printf "%s\\n" "$@" > "$TEST_ROOT/uv-args"\nexit 0\n')
    _executable(bin_dir / "databricks", "exit 0\n")
    _executable(
        mocks / "sed",
        '[ -z "${DATABRICKS_BEARER+x}" ] || exit 99\n'
        + (
            'if [ "$1" = -i ]; then shift 2; exec /usr/bin/sed -i "$@"; fi\n'
            if sys.platform != "darwin"
            else ""
        )
        + 'exec /usr/bin/sed "$@"\n',
    )
    _executable(
        mocks / "curl",
        'if [ "$1" = -fsSL ]; then\n'
        '  printf "node installer fixture" > "$3"\n'
        "else\n"
        "  cat >/dev/null\n"
        '  printf \'{"access_token":"test-token"}\'\n'
        "fi\n",
    )
    _executable(mocks / "plutil", 'cat >/dev/null\nprintf "test-token"\n')
    _executable(
        mocks / "installer",
        'printf "installed\\n" >> "$TEST_ROOT/node-install"\n'
        "for tool in node npm; do\n"
        '  /bin/ln -s /usr/bin/true "$npm_config_prefix/bin/$tool"\n'
        "done\n",
    )
    _executable(
        bin_dir / "ug",
        'if [ "$1" = --version ]; then echo "9.9.9"; exit 0; fi\n'
        'printf "%s\\n" "$*" > "$TEST_ROOT/configure-args"\n'
        'printf "%s\\n" "$npm_config_prefix" "$HOME" "$DATABRICKS_BEARER" '
        '> "$TEST_ROOT/configure-env"\n'
        'if [ "${UG_EXIT:-0}" != 0 ]; then exit "$UG_EXIT"; fi\n'
        "for agent in claude codex; do\n"
        '  [ "$agent" != "${MISSING_AGENT:-}" ] || continue\n'
        '  /bin/ln -sf /usr/bin/true "$npm_config_prefix/bin/$agent"\n'
        "done\n",
    )
    text = SCRIPT.read_text()
    text = text.replace("/usr/local", str(shared)).replace("/var/root", str(tmp_path / "root"))
    text = text.replace(f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin", f"{bin_dir}:{mocks}")
    text = text.replace("/etc/zshrc", str(etc / "zshrc"))
    text = text.replace("/etc/bashrc", str(etc / "bashrc"))
    text = text.replace("/usr/bin/curl", str(mocks / "curl"))
    text = text.replace("/usr/sbin/installer", str(mocks / "installer"))
    text = re.sub(
        r"NODE_SHA256=[0-9a-f]+",
        "NODE_SHA256=" + hashlib.sha256(b"node installer fixture").hexdigest(),
        text,
    )
    script = tmp_path / "provision.sh"
    script.write_text(text)
    env = {"PATH": str(mocks), "TMPDIR": str(downloads), "TEST_ROOT": str(tmp_path)}

    def run(*, node_present=False, extra=(), **overrides):
        if node_present:
            for name in ("node", "npm"):
                (bin_dir / name).symlink_to("/usr/bin/true")
        return subprocess.run(
            [
                "/bin/bash",
                str(script),
                "/",
                "computer",
                "user",
                "https://workspace.invalid/",
                "id",
                "secret",
                *extra,
            ],
            env={**env, **overrides},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )

    return run, tmp_path


def test_provision_delegates_agents_and_marks_mdm(provision):
    run, root = provision
    result = run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "configure-args").read_text().split() == [
        "configure",
        "--global",
        "--mdm",
        "--workspace",
        "https://workspace.invalid",
        "--agents",
        "claude,codex",
    ]
    assert (root / "configure-env").read_text().splitlines() == [
        str(root / "usr/local"),
        str(root / "root"),
        "test-token",
    ]
    assert (root / "node-install").read_text() == "installed\n"
    assert "Installed Unity Gateway version: 9.9.9" in result.stdout
    assert list((root / "downloads").iterdir()) == []
    for name in ("zshrc", "bashrc"):
        content = (root / "etc" / name).read_text()
        assert content.startswith("# existing settings\n")
        assert "alias claude='UG_SKIP_OS_SETTINGS=1 ug claude'" in content
        assert "alias codex='UG_SKIP_OS_SETTINGS=1 ug codex'" in content


@pytest.mark.parametrize(
    ("extra", "flags"),
    [
        (("user@example.com",), ["--principal", "user@example.com"]),
        (("", "eng,ml"), ["--group", "eng,ml"]),
        (("", ""), []),
    ],
)
def test_provision_passes_the_override_target(provision, extra, flags):
    run, root = provision
    result = run(extra=extra)
    assert result.returncode == 0, result.stdout + result.stderr
    base = ["configure", "--global", "--mdm", "--workspace", "https://workspace.invalid"]
    assert (root / "configure-args").read_text().split() == [
        *base,
        "--agents",
        "claude,codex",
        *flags,
    ]


def test_provision_rejects_principal_with_groups_before_installing(provision):
    run, root = provision
    result = run(extra=("user@example.com", "eng"))
    assert result.returncode == 2
    assert "not both" in result.stderr
    assert not (root / "node-install").exists()
    assert not (root / "configure-args").exists()


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (("   ", ""), "not only whitespace"),
        (("", "eng,"), "non-empty group names"),
        (("", "eng,,ml"), "non-empty group names"),
        (("", "   "), "not only whitespace"),
    ],
)
def test_provision_rejects_a_bad_override_target_before_installing(provision, extra, message):
    run, root = provision
    result = run(extra=extra)
    assert result.returncode == 2
    assert message in result.stderr
    assert not (root / "node-install").exists()
    assert not (root / "configure-args").exists()


def test_provision_trims_the_override_target(provision):
    run, root = provision
    result = run(extra=(" user@example.com ", ""))
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "configure-args").read_text().split() == [
        "configure",
        "--global",
        "--mdm",
        "--workspace",
        "https://workspace.invalid",
        "--agents",
        "claude,codex",
        "--principal",
        "user@example.com",
    ]
    result = run(extra=("", " eng , ml "))
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "configure-args").read_text().split() == [
        "configure",
        "--global",
        "--mdm",
        "--workspace",
        "https://workspace.invalid",
        "--agents",
        "claude,codex",
        "--group",
        "eng,ml",
    ]


def test_provision_reuses_shared_node_and_rewrites_aliases(provision):
    run, root = provision
    for result in (run(node_present=True), run()):
        assert result.returncode == 0, result.stdout + result.stderr
    assert not (root / "node-install").exists()
    for name in ("zshrc", "bashrc"):
        assert (root / "etc" / name).read_text().count("# BEGIN unity-gateway") == 1


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_provision_accepts_a_single_agent_workspace(provision, agent):
    run, root = provision
    result = run(MISSING_AGENT=agent)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (root / "usr/local/bin" / agent).exists()
    assert "# BEGIN unity-gateway" in (root / "etc/zshrc").read_text()


def test_provision_propagates_configure_failure(provision):
    run, root = provision
    assert run(UG_EXIT="42").returncode == 42
    assert "# BEGIN unity-gateway" not in (root / "etc/zshrc").read_text()


def test_provision_rejects_bad_node_checksum(provision):
    run, root = provision
    _executable(root / "mocks/curl", 'printf "corrupt installer" > "$3"\n')
    result = run()
    assert result.returncode != 0
    assert not (root / "node-install").exists()
    assert not (root / "configure-args").exists()
    assert list((root / "downloads").iterdir()) == []


def test_provision_installs_the_latest_pypi_release_by_default(provision):
    run, root = provision
    result = run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "uv-args").read_text().split() == [
        "tool",
        "install",
        "--force",
        "--reinstall",
        "unity-gateway",
    ]


def test_provision_pins_the_pypi_version_when_asked(provision):
    run, root = provision
    result = run(UG_VERSION="0.2.3")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "uv-args").read_text().split() == [
        "tool",
        "install",
        "--force",
        "--reinstall",
        "unity-gateway==0.2.3",
    ]


def test_provision_installs_a_git_ref_when_asked(provision):
    run, root = provision
    result = run(UG_REF="v0.2.2")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "uv-args").read_text().split() == [
        "tool",
        "install",
        "--force",
        "--reinstall",
        "git+https://github.com/databricks/unity-gateway@v0.2.2",
    ]


def test_provision_rejects_version_and_ref_together(provision):
    run, root = provision
    result = run(UG_VERSION="0.2.3", UG_REF="v0.2.2")
    assert result.returncode == 1
    assert "Set either UG_VERSION or UG_REF, not both." in result.stderr
    assert not (root / "uv-args").exists()
