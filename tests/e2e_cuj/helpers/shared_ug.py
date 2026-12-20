"""Install the checked-out ug in a shared location for global configure CUJs."""

import os
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path

from tests.integration.utils.evidence import fresh_id


@contextmanager
def shared_ug_install(cuj_name: str):
    sudo = shutil.which("sudo")
    uv = shutil.which("uv")
    assert sudo, f"{cuj_name.upper()} --global checks need sudo."
    assert uv, f"{cuj_name.upper()} --global checks need uv on PATH."
    repo_root = Path(__file__).resolve().parents[3]
    root = Path("/opt") / f"ug-{cuj_name}-{fresh_id()}"
    subprocess.run(
        [sudo, "-n", "install", "-d", "-m", "0755", "-o", str(os.getuid()), str(root)],
        check=True,
        timeout=30,
    )
    try:
        keep = (
            "PATH",
            "HOME",
            "LANG",
            "LC_ALL",
            "UV_INDEX_URL",
            "UV_HTTP_TIMEOUT",
            "UV_HTTP_RETRIES",
            "UV_CACHE_DIR",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "REQUESTS_CA_BUNDLE",
            "HTTPS_PROXY",
            "HTTP_PROXY",
            "NO_PROXY",
        )
        env = {key: os.environ[key] for key in keep if key in os.environ}
        env.update(
            {
                "UV_TOOL_DIR": str(root / "tools"),
                "UV_TOOL_BIN_DIR": str(root / "bin"),
                "UV_PYTHON_INSTALL_DIR": str(root / "python"),
            }
        )
        subprocess.run(
            [
                uv,
                "tool",
                "install",
                "--force",
                "--python-preference",
                "only-managed",
                str(repo_root),
            ],
            env=env,
            check=True,
            timeout=300,
        )
        binary = root / "bin" / "ug"
        assert binary.is_file(), f"Missing shared ug binary at {binary}"
        yield binary, Path(sudo)
    finally:
        subprocess.run([sudo, "-n", "rm", "-rf", str(root)], check=False, timeout=60)
