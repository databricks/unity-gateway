"""Keep the three independently packaged MDM installers on the same ug revision."""

import re
from pathlib import Path

MDM = Path(__file__).resolve().parents[1] / "scripts" / "mdm"


def test_mdm_installers_pin_the_same_ug_ref():
    shell_refs = {
        name: re.search(r'UG_REF="\$\{UG_REF:-([^}"]+)\}"', (MDM / name).read_text())
        for name in ("macos-provision.sh", "linux-provision.sh")
    }
    windows_ref = re.search(
        r"\[string\]\$UgRef = '([^']+)'",
        (MDM / "windows-provision.ps1").read_text(),
    )
    refs = {
        **{name: match.group(1) if match else None for name, match in shell_refs.items()},
        "windows-provision.ps1": windows_ref.group(1) if windows_ref else None,
    }
    assert all(refs.values()), f"Missing installer default ref: {refs}"
    assert len(set(refs.values())) == 1, f"Installer default refs differ: {refs}"
