"""Bounded, credential-free connection evidence after a package build fails."""

from __future__ import annotations

import datetime as dt
import json
import os
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit


def capture(index: str, output: Path, *, env: dict[str, str], shard: str) -> None:
    try:
        target = urlsplit(index)
        if target.scheme not in {"http", "https"} or not target.hostname:
            return
        port = target.port or (443 if target.scheme == "https" else 80)
        with (output / "index-connection.log").open("w", encoding="utf-8") as log:
            context = {
                "stage": "context",
                "host": target.hostname,
                "shard": shard,
                "probe_route": "direct",
                "python": sys.version.split()[0],
                "platform": sys.platform,
                "proxy_configured": any(env.get(key) for key in ("HTTP_PROXY", "HTTPS_PROXY")),
                **{
                    key: os.environ.get(key, "unavailable")[:512]
                    for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB", "GITHUB_SHA")
                },
            }
            log.write(json.dumps(context) + "\n")
            log.flush()
            try:
                result = subprocess.run(  # noqa: TID251 - runs before UG is installed
                    [
                        sys.executable,
                        str(Path(__file__).resolve()),
                        target.hostname,
                        str(port),
                        target.scheme,
                    ],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                )
                if result.returncode:
                    log.write(
                        json.dumps({"stage": "collector", "exitcode": result.returncode}) + "\n"
                    )
            except (OSError, subprocess.TimeoutExpired) as exc:
                log.write(json.dumps({"stage": "collector", "error": type(exc).__name__}) + "\n")
    except (OSError, ValueError):
        # Evidence must never replace the original build failure.
        pass


def probe(host: str, port: int, scheme: str) -> None:
    started = time.monotonic()

    def emit(stage: str, **fields) -> None:
        print(
            json.dumps(
                {
                    "stage": stage,
                    "at": dt.datetime.now(dt.UTC).isoformat(),
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                    **fields,
                }
            ),
            flush=True,
        )

    stage = "dns"
    try:
        emit(stage, outcome="started")
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        emit(stage, outcome="success", address_count=len(addresses))
        # shortcut: first address bounds latency; trace all if uv's address choice matters.
        family, kind, protocol, _, address = addresses[0]
        stage = "tcp"
        emit(stage, outcome="started", family=family)
        with socket.socket(family, kind, protocol) as connection:
            connection.settimeout(3)
            connection.connect(address)
            emit(stage, outcome="success")
            if scheme == "https":
                stage = "tls"
                emit(stage, outcome="started")
                with ssl.create_default_context().wrap_socket(connection, server_hostname=host):
                    emit(stage, outcome="success")
    except OSError as exc:
        emit(stage, outcome="failure", error=type(exc).__name__, errno=exc.errno)


if __name__ == "__main__":
    probe(sys.argv[1], int(sys.argv[2]), sys.argv[3])
