"""Start the plain-HTTP loopback Mock LLM server detached for a CI job."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

DEFAULT_NO_PROXY = (
    "127.0.0.1,localhost,::1,"
    "pypi.org,files.pythonhosted.org,github.com,codeload.github.com,"
    "release-assets.githubusercontent.com,objects.githubusercontent.com,"
    "auth.openai.com,chatgpt.com,api.anthropic.com,platform.claude.com,claude.ai"
)


def _is_disposable_path(target: Path) -> bool:
    """Return True when target lives under a temp directory or GitHub Actions runner."""
    if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
        return True
    resolved = target.resolve()
    roots: list[Path] = [Path(tempfile.gettempdir()).resolve()]
    for env_key in ("RUNNER_TEMP", "TEMP", "TMP", "TMPDIR"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            roots.append(Path(raw).resolve())
    for extra in ("/tmp", "/private/tmp"):
        p = Path(extra)
        if p.exists():
            roots.append(p.resolve())
    return any(resolved == root or root in resolved.parents for root in roots)


def install_venv_sitecustomize(
    python_exe: Path | str,
    state_dir: Path,
    *,
    allow_non_temp: bool = False,
) -> Path | None:
    """Install a lightweight sitecustomize.py into a disposable test venv's site-packages.

    Restores HTTPS_PROXY + ephemeral CA env vars inside stripped-env hook subprocesses
    (e.g., Cowork Desktop hooks and Codex MCP proxies) with zero changes to src/ucode/.
    Refuses to modify any Python environment outside a temp directory unless running in
    GitHub Actions or explicitly opted in via `allow_non_temp=True`.
    """
    proxy_env_path = state_dir / "proxy-env.json"
    if not proxy_env_path.is_file():
        return None
    try:
        out = subprocess.check_output(  # noqa: TID251
            [str(python_exe), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            text=True,
            timeout=15,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not out:
        return None
    purelib = Path(out)
    if not purelib.is_dir():
        return None
    if not allow_non_temp and not _is_disposable_path(purelib):
        raise RuntimeError(
            f"Refusing to install sitecustomize.py into non-disposable Python path: {purelib} "
            "(pass allow_non_temp=True or run inside GITHUB_ACTIONS / a temp venv)"
        )
    target = purelib / "sitecustomize.py"
    code = (
        "import json, os\n"
        "from pathlib import Path\n"
        f"_p = Path({str(proxy_env_path)!r})\n"
        "if _p.is_file():\n"
        "    try:\n"
        "        for _k, _v in json.loads(_p.read_text(encoding='utf-8')).items():\n"
        "            if isinstance(_v, str) and _v:\n"
        "                os.environ.setdefault(_k, _v)\n"
        "    except Exception:\n"
        "        pass\n"
    )
    target.write_text(code, encoding="utf-8")
    return target


def _wait_for_ready_file(
    ready_path: Path, log_path: Path, *, timeout: float = 45.0
) -> dict[str, object]:
    """Poll ready.json until it exists and parses cleanly (retrying Windows NTFS lock races)."""
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        if ready_path.is_file():
            try:
                parsed = json.loads(ready_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict) and parsed.get("url"):
                    return parsed
            except (PermissionError, OSError, json.JSONDecodeError) as exc:
                last_err = exc
        time.sleep(0.1)
    tail = (
        log_path.read_text(encoding="utf-8", errors="replace")[-2000:] if log_path.is_file() else ""
    )
    extra = f" (last error: {last_err})" if last_err else ""
    raise RuntimeError(
        f"Mock LLM server did not become ready within {timeout:.0f}s{extra}:\n{tail}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Launch loopback Mock LLM server detached")
    parser.add_argument("--upstream", default="")
    parser.add_argument("--mode", choices=("mock", "passthrough"), default="mock")
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument(
        "--install-venv-sitecustomize",
        default="",
        help="Path to a disposable test venv Python executable to equip with proxy sitecustomize.py",
    )
    args = parser.parse_args(argv)

    upstream = (
        args.upstream.strip()
        or os.environ.get("UCODE_TEST_WORKSPACE", "").strip()
        or os.environ.get("E2E_ADMIN_WORKSPACE", "").strip()
        or os.environ.get("DATABRICKS_HOST", "").strip()
    ).rstrip("/")

    repo_root = Path(__file__).resolve().parents[2]
    state_dir = args.state_dir.resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    ready_path = state_dir / "ready.json"
    if ready_path.exists():
        ready_path.unlink()
    log_path = state_dir / "mock-llm.log"

    cmd = [
        sys.executable,
        "-m",
        "scripts.mock_llm.server",
        "--port",
        str(args.port),
        "--upstream",
        upstream,
        "--mode",
        args.mode,
        "--state-dir",
        str(state_dir),
        "--eager-tls",
    ]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )

    kwargs: dict[str, object] = {
        "cwd": str(repo_root),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
    }
    if platform.system() == "Windows":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        kwargs["start_new_session"] = True

    with log_path.open("wb") as log_file:
        kwargs["stdout"] = log_file
        subprocess.Popen(cmd, **kwargs)  # noqa: TID251  # type: ignore[arg-type]

    ready = _wait_for_ready_file(ready_path, log_path, timeout=45.0)
    url = str(ready["url"])
    ca_cert = str(ready.get("ca_cert") or "")
    ca_bundle = str(ready.get("ca_bundle") or "")
    ca_spki = str(ready.get("ca_spki") or "")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    health: dict[str, object] = {}
    health_deadline = time.monotonic() + 10.0
    while True:
        try:
            with opener.open(f"{url}/__ug_mock_llm_health", timeout=5) as resp:
                assert resp.status == 200, f"Unexpected health status {resp.status}"
                health = json.loads(resp.read().decode("utf-8"))
                break
        except OSError:
            if time.monotonic() >= health_deadline:
                raise
            time.sleep(0.1)
    print(f"[mock-llm] ready: {health}", flush=True)

    # Single source of truth for proxy + ephemeral CA env across shell steps, Python runners,
    # PowerShell scripts, and disposable venv sitecustomize.py.
    proxy_env: dict[str, str] = {
        "HTTP_PROXY": url,
        "HTTPS_PROXY": url,
        "ALL_PROXY": url,
        "http_proxy": url,
        "https_proxy": url,
        "NO_PROXY": DEFAULT_NO_PROXY,
        "no_proxy": DEFAULT_NO_PROXY,
        "UG_TLS_TRUST_STORE": "python",
        "UG_MOCK_LLM_URL": url,
        "UG_MOCK_LLM_MODE": args.mode,
    }
    if ca_bundle:
        proxy_env["SSL_CERT_FILE"] = ca_bundle
        proxy_env["REQUESTS_CA_BUNDLE"] = ca_bundle
        proxy_env["CODEX_CA_CERTIFICATE"] = ca_bundle
    if ca_cert:
        proxy_env["NODE_EXTRA_CA_CERTS"] = ca_cert
    (state_dir / "proxy-env.json").write_text(
        json.dumps(proxy_env, indent=2) + "\n", encoding="utf-8"
    )
    shell_lines = [f"export {k}={shlex.quote(v)}" for k, v in proxy_env.items()]
    (state_dir / "proxy-env.sh").write_text("\n".join(shell_lines) + "\n", encoding="utf-8")
    if args.install_venv_sitecustomize:
        installed = install_venv_sitecustomize(args.install_venv_sitecustomize, state_dir)
        print(f"[mock-llm] installed venv sitecustomize: {installed}", flush=True)

    gh_env = os.environ.get("GITHUB_ENV")
    if gh_env:
        with Path(gh_env).open("a", encoding="utf-8") as fh:
            fh.write(f"UG_MOCK_LLM_URL={url}\n")
            fh.write(f"UG_MOCK_LLM_MODE={args.mode}\n")
            fh.write(f"UG_MOCK_LLM_STATE_DIR={state_dir}\n")
            if ca_cert:
                fh.write(f"UG_MOCK_CA_CERT={ca_cert}\n")
            if ca_bundle:
                fh.write(f"UG_MOCK_CA_BUNDLE={ca_bundle}\n")
            if ca_spki:
                fh.write(f"UG_MOCK_CA_SPKI={ca_spki}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
