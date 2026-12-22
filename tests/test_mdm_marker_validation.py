"""Validate the provisioning marker check without running provisioning scripts."""

import re
import subprocess
from pathlib import Path

import pytest

MDM = Path(__file__).parent.parent / "scripts" / "mdm"


@pytest.mark.parametrize("name", ["linux-provision.sh", "macos-provision.sh"])
@pytest.mark.parametrize(
    ("text", "valid"),
    [
        ("ordinary settings\n", True),
        ("# BEGIN unity-gateway\nold\n# END unity-gateway\n", True),
        (
            "# BEGIN unity-gateway\na\n# END unity-gateway\n"
            "# BEGIN unity-gateway\nb\n# END unity-gateway\n",
            True,
        ),
        ("# BEGIN unity-gateway\nold\n", False),
        ("# END unity-gateway\n", False),
        ("# END unity-gateway\n# BEGIN unity-gateway\n", False),
        ("# BEGIN unity-gateway\n# BEGIN unity-gateway\n# END unity-gateway\n", False),
        ("# BEGIN unity-gateway\n# END unity-gateway\n# BEGIN unity-gateway\n", False),
    ],
)
def test_legacy_marker_validator(name, text, valid):
    source = (MDM / name).read_text()
    match = re.search(r"if ! awk '([\s\S]*?)' \"\$rc\"; then", source)
    assert match
    result = subprocess.run(
        ["awk", match.group(1)], input=text, text=True, capture_output=True, timeout=5
    )
    assert (result.returncode == 0) is valid, result.stderr
