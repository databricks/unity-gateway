"""Run the Jamf script with redirected paths and stubbed installers, never as root."""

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
    for name in ("mkdir", "rm", "cat", "awk"):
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
        'printf "%s\\n" "$*" >> "$TEST_ROOT/curl-log"\n'
        "cat >/dev/null\n"
        'printf \'{"access_token":"test-token"}\'\n',
    )
    _executable(mocks / "plutil", 'cat >/dev/null\nprintf "test-token"\n')
    _executable(
        mocks / "installer",
        'printf "installed\\n" >> "$TEST_ROOT/installer-log"\n',
    )
    _executable(
        bin_dir / "ug",
        'if [ "$1" = --version ]; then echo "9.9.9"; exit 0; fi\n'
        'printf "%s\\n" "$*" > "$TEST_ROOT/configure-args"\n'
        'printf "%s\\n" "${npm_config_prefix-unset}" "$HOME" "$DATABRICKS_BEARER" '
        '> "$TEST_ROOT/configure-env"\n'
        'exit "${UG_EXIT:-0}"\n',
    )
    text = SCRIPT.read_text()
    text = text.replace("/usr/local", str(shared)).replace("/var/root", str(tmp_path / "root"))
    text = text.replace(f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin", f"{bin_dir}:{mocks}")
    text = text.replace("/etc/zshrc", str(etc / "zshrc"))
    text = text.replace("/etc/bashrc", str(etc / "bashrc"))
    text = text.replace("/usr/bin/curl", str(mocks / "curl"))
    text = text.replace("/usr/sbin/installer", str(mocks / "installer"))
    script = tmp_path / "provision.sh"
    script.write_text(text)
    env = {"PATH": str(mocks), "TEST_ROOT": str(tmp_path)}

    def run(*, extra=(), **overrides):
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
        "--skip-installs",
    ]
    assert (root / "configure-env").read_text().splitlines() == [
        "unset",
        str(root / "root"),
        "test-token",
    ]
    assert "Installed Unity Gateway version: 9.9.9" in result.stdout
    assert not (root / "installer-log").exists()
    assert "nodejs.org" not in (root / "curl-log").read_text()
    for name in ("zshrc", "bashrc"):
        assert (root / "etc" / name).read_text() == "# existing settings\n"


def test_provision_removes_legacy_alias_blocks_and_keeps_other_content(provision):
    run, root = provision
    legacy = (
        "# before\n"
        "# BEGIN unity-gateway (managed by MDM)\n"
        "alias claude='UG_SKIP_OS_SETTINGS=1 ug claude'\n"
        "alias codex='UG_SKIP_OS_SETTINGS=1 ug codex'\n"
        "# END unity-gateway\n"
        "alias ll='ls -l'\n"
        "alias claude='my-claude'\n"
    )
    for name in ("zshrc", "bashrc"):
        (root / "etc" / name).write_text(legacy)
    for _ in range(2):
        result = run()
        assert result.returncode == 0, result.stdout + result.stderr
    for name in ("zshrc", "bashrc"):
        assert (root / "etc" / name).read_text() == (
            "# before\nalias ll='ls -l'\nalias claude='my-claude'\n"
        )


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
        "--skip-installs",
        *flags,
    ]


def test_provision_rejects_principal_with_groups_before_installing(provision):
    run, root = provision
    result = run(extra=("user@example.com", "eng"))
    assert result.returncode == 2
    assert "not both" in result.stderr
    assert not (root / "uv-args").exists()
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
    assert not (root / "uv-args").exists()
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
        "--skip-installs",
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
        "--skip-installs",
        "--group",
        "eng,ml",
    ]


@pytest.mark.parametrize(
    "malformed",
    [
        "# BEGIN unity-gateway\n# missing end\n",
        "# END unity-gateway\n# BEGIN unity-gateway\n",
        "# BEGIN unity-gateway\n# BEGIN unity-gateway\n# END unity-gateway\n",
        "# BEGIN unity-gateway\n# END unity-gateway\n# BEGIN unity-gateway\n",
    ],
)
def test_provision_refuses_malformed_alias_blocks_before_changes(provision, malformed):
    run, root = provision
    first = root / "etc/zshrc"
    rc = root / "etc/bashrc"
    original = "# BEGIN unity-gateway\nalias claude=ug\n# END unity-gateway\n"
    first.write_text(original)
    rc.write_text(malformed)
    result = run()
    assert result.returncode == 1
    assert "malformed unity-gateway markers" in result.stderr
    assert first.read_text() == original
    assert rc.read_text() == malformed
    assert not (root / "uv-args").exists()
    assert not (root / "configure-args").exists()


def test_provision_propagates_configure_failure(provision):
    run, root = provision
    assert run(UG_EXIT="42").returncode == 42
    assert (root / "etc/zshrc").read_text() == "# existing settings\n"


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
