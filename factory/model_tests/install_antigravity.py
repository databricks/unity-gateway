"""Install the newest Antigravity CLI, which Google doesn't publish on npm.

Google's release manifest names the current build and its SHA-512, so the checksum catches a broken
download, not a tampered release. The integration tests pin their build; this job tests the newest
one, like the agents it installs from npm. It uses the same installer, which never runs an install
script.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.run_integration import install_native_agent  # noqa: E402

MANIFEST = (
    "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app"
    "/manifests/linux_amd64.json"
)


def current_build(manifest: dict) -> tuple[str, str]:
    """The build ID and SHA-512 in Google's manifest."""
    build = re.search(r"/antigravity-cli/(\d+\.\d+\.\d+-\d+)/", str(manifest.get("url")))
    digest = str(manifest.get("sha512"))
    if build is None or not re.fullmatch(r"[0-9a-f]{128}", digest):
        raise SystemExit("Google's Antigravity manifest has an unexpected format.")
    return build.group(1), digest


def main() -> None:
    with urllib.request.urlopen(MANIFEST, timeout=30) as response:
        build, digest = current_build(json.load(response))
    install_native_agent("antigravity", build, Path(sys.argv[1]), sha512=digest)
    print(f"Installed Antigravity {build}.")


if __name__ == "__main__":
    main()
