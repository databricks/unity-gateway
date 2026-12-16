"""Compatibility path for Sandbox images whose ug predates `ug cloud-probe`.

Everything that exists only for those images lives in this module and in cloud_remote.py. To
retire the path, delete both files and the `protocol < 1` branch in cloud.py once no supported
image lacks `ug cloud-probe`.
"""

from __future__ import annotations

import re
from pathlib import Path

# Reported for an image whose probe answer carries no protocol field.
LEGACY_PROTOCOL = 0

_ADAPTER = Path(__file__).with_name("cloud_remote.py")

# Prints only readiness and saved ug state. Never emits credential contents. workspace/profile
# let the launcher apply the same no-overwrite rules as the modern probe instead of silently
# reconfiguring a Sandbox saved for another workspace or profile.
_LEGACY_PROBE = """
import configparser, json, pathlib, sys
from importlib import metadata
from ucode.state import load_state
def norm(url):
    # Same rule as ucode.ui.normalize_workspace_url, inline: an image's ug may predate ucode.ui.
    url = url.strip()
    if not url.startswith(('http://', 'https://')):
        url = 'https://' + url
    return url.rstrip('/').lower()
cfg = configparser.ConfigParser(interpolation=None)
cfg.read(pathlib.Path.home() / '.databrickscfg')
profile = cfg.defaults()
host = norm(sys.argv[1]) if sys.argv[1].strip() else ''
credential = bool(profile.get('token', '').strip()) and bool(host) and norm(profile.get('host', '')) == host
state = load_state()
workspace = state.get('workspace') if isinstance(state.get('workspace'), str) and state.get('workspace') else None
saved_profile = state.get('profile') if isinstance(state.get('profile'), str) else None
ready = credential and state.get('use_pat') is True and saved_profile == 'DEFAULT' and workspace is not None and norm(workspace) == host
version = None
for dist in ('unity-gateway', 'ucode'):
    try:
        version = metadata.version(dist)
        break
    except metadata.PackageNotFoundError:
        pass
print(json.dumps({'credential_available': credential, 'configured': ready, 'workspace': workspace, 'profile': saved_profile, 'version': version}))
"""


def is_legacy_image(stderr: str) -> bool:
    """Whether a Sandbox's ug rejected `cloud-probe` as an unknown command."""
    return "No such command" in stderr and "cloud-probe" in stderr


def legacy_probe_argv(host: str) -> list[str]:
    return ["python3", "-c", _LEGACY_PROBE, host]


def lacks_ucode(stderr: str) -> bool:
    """Whether the compatibility probe's python3 cannot import ucode, so it reports nothing."""
    return re.search(r"No module named ['\"]?ucode\b", stderr) is not None


def legacy_launch_argv(agent: str, args: list[str], host: str) -> list[str]:
    # The adapter filters Rich status output for an image whose ug has no quiet startup.
    return [
        "env",
        "_UCODE_DISPATCH_ACTIVE=1",
        "python3",
        "-c",
        _ADAPTER.read_text(encoding="utf-8"),
        agent,
        "--workspace",
        host,
        *args,
    ]
