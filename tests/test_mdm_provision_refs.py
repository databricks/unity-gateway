"""Keep the three independently packaged MDM installers on the same release source."""

from pathlib import Path

MDM = Path(__file__).resolve().parents[1] / "scripts" / "mdm"


def test_mdm_installers_share_the_pypi_default_and_overrides():
    # All three installers install the latest PyPI release by default, with the
    # same optional pinned-version and git-ref overrides.
    for name in ("macos-provision.sh", "linux-provision.sh"):
        text = (MDM / name).read_text()
        assert 'UG_VERSION="${UG_VERSION:-}"' in text, name
        assert 'UG_REF="${UG_REF:-}"' in text, name
    windows = (MDM / "windows-provision.ps1").read_text()
    assert "[string]$UgVersion = $env:UG_VERSION" in windows
    assert "[string]$UgRef = $env:UG_REF" in windows
