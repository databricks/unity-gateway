import hashlib
import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("case", ["valid-cache", "partial-cache", "bad-download"])
@pytest.mark.skipif(
    os.name != "posix", reason="Desktop archive verification uses POSIX shell tools"
)
def test_desktop_archive_is_verified_before_use(tmp_path, case):
    archive = tmp_path / "Claude.zip"
    expected = b"verified archive contents"
    archive.write_bytes(expected if case == "valid-cache" else b"partial cache")
    download = tmp_path / "download"
    download.write_bytes(b"bad download" if case == "bad-download" else expected)
    counter = tmp_path / "downloads"
    tools = tmp_path / "bin"
    tools.mkdir()
    curl = tools / "curl"
    curl.write_text(
        '#!/bin/sh\nwhile [ "$1" != "--output" ]; do shift; done\n'
        'printf x >> "$TEST_DOWNLOAD_COUNT"\ncp "$TEST_DOWNLOAD_FILE" "$2"\n'
    )
    curl.chmod(0o755)
    helper = (
        Path(__file__).resolve().parents[1] / "scripts/cowork-inference/macos/verified-archive.sh"
    )
    env = {
        **os.environ,
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "TEST_DOWNLOAD_FILE": str(download),
        "TEST_DOWNLOAD_COUNT": str(counter),
    }
    # The network is unavailable; exercise the real cache and checksum logic with a local download.
    result = subprocess.run(
        [
            "/bin/bash",
            str(helper),
            str(archive),
            "https://example.invalid/pinned.zip",
            hashlib.sha256(expected).hexdigest(),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is (case != "bad-download")
    assert (counter.read_text() if counter.exists() else "") == (
        "" if case == "valid-cache" else "x"
    )
    if case != "bad-download":
        assert archive.read_bytes() == expected
