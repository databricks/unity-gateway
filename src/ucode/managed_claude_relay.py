"""On-demand managed Claude relay, leased by live launcher connections."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

from ucode import background_service, config_io
from ucode.constants import CLAUDE_RELAY_FIXED_PORT, CLAUDE_RELAY_PATH
from ucode.custom_oauth import state_cli_profile
from ucode.os_compatibility import subprocess_cross_os
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock

_LEASE_PATH = CLAUDE_RELAY_PATH + "/_ug/lease"
_START_TIMEOUT = 15.0
_HANDSHAKE_TIMEOUT = 7.0  # Includes the same-user check on macOS/Windows.


def _proof(key: str, nonce: str) -> str:
    return hmac.new(key.encode(), nonce.encode(), hashlib.sha256).hexdigest()


@contextmanager
def _locked(path: Path, timeout: float) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Never unlink a lock file: a waiter may already hold the old inode.
    with path.open("a+b") as handle:
        acquire_exclusive_file_lock(handle, timeout=timeout)
        try:
            yield
        finally:
            release_file_lock(handle)


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _join(port: int, key: str) -> socket.socket | None:
    nonce = secrets.token_hex(32)
    deadline = time.monotonic() + _HANDSHAKE_TIMEOUT
    try:
        connection = socket.create_connection(("127.0.0.1", port), _HANDSHAKE_TIMEOUT)
    except ConnectionRefusedError:
        return None
    try:
        # Only a fresh nonce goes to an unverified listener. No key, state or credentials.
        connection.sendall(
            f"GET {_LEASE_PATH} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nX-UG-Nonce: {nonce}\r\n\r\n".encode()
        )
        response = b""
        while b"\r\n\r\n" not in response:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or len(response) >= 4096:
                raise RuntimeError("Managed Claude relay ownership handshake failed.")
            connection.settimeout(remaining)
            chunk = connection.recv(min(1024, 4096 - len(response)))
            if not chunk:
                raise RuntimeError("Managed Claude relay ownership handshake failed.")
            response += chunk
        lines = response.split(b"\r\n")
        expected = b"X-UG-Relay-Proof: " + _proof(key, nonce).encode()
        if lines[0] != b"HTTP/1.0 200 OK" or not any(
            hmac.compare_digest(line, expected) for line in lines[1:]
        ):
            raise RuntimeError("Managed Claude relay ownership handshake failed.")
        connection.settimeout(None)
        return connection
    except BaseException:
        connection.close()
        raise


@contextmanager
def session(
    state: dict, *, directory: Path | None = None, port: int | None = None
) -> Iterator[None]:
    port = CLAUDE_RELAY_FIXED_PORT if port is None else port
    if port == CLAUDE_RELAY_FIXED_PORT:
        background_service.check_legacy_claude_port_conflict()
    directory = directory if directory is not None else config_io.APP_DIR
    metadata = directory / "managed-claude-relay.json"
    lock = directory / "managed-claude-relay.lock"
    identity = {
        "protocol": 1,
        "workspace": state["workspace"],
        "profile": state_cli_profile(state),
        "workspace_id": state.get("workspace_id"),
        "provider": state.get("_claude_launch_provider"),
    }
    connection = None
    process = None
    try:
        with _locked(lock, _START_TIMEOUT):
            saved = _read(metadata)
            if isinstance(saved.get("key"), str):
                connection = _join(port, saved["key"])
            if connection is not None:
                if saved.get("identity") != identity:
                    raise RuntimeError(
                        "Managed Claude relay is serving another workspace, profile or provider. "
                        "Close its ug claude sessions before switching."
                    )
            else:
                key = secrets.token_hex(32)
                payload = {
                    "identity": identity,
                    "key": key,
                    "port": port,
                    "directory": str(directory),
                }
                options = (
                    {
                        "creationflags": subprocess.DETACHED_PROCESS
                        | subprocess.CREATE_NEW_PROCESS_GROUP
                    }
                    if os.name == "nt"
                    else {"start_new_session": True}
                )
                process = subprocess_cross_os.popen(
                    [sys.executable, "-m", "ucode.managed_claude_relay"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    close_fds=True,
                    **options,
                )
                assert process.stdin is not None
                try:
                    process.stdin.write(json.dumps(payload))
                finally:
                    process.stdin.close()
                deadline = time.monotonic() + _START_TIMEOUT
                while True:
                    saved = _read(metadata)
                    if saved.get("key") == key:
                        if saved.get("error"):
                            metadata.unlink(missing_ok=True)
                            raise RuntimeError(str(saved["error"]))
                        connection = _join(port, key)
                        if connection is None:
                            raise RuntimeError("Managed Claude relay stopped during startup.")
                        break
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError(
                            "Managed Claude relay could not start; no agent was launched."
                        )
                    time.sleep(0.05)
    except (OSError, TimeoutError) as exc:
        if connection is not None:
            connection.close()
        raise RuntimeError(
            f"Could not join managed Claude relay on 127.0.0.1:{port}; "
            "port may belong to another program. No agent was launched."
        ) from exc
    except BaseException:
        if connection is not None:
            connection.close()
        raise
    finally:
        if process is not None and connection is None:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)
            with _locked(lock, _START_TIMEOUT):
                if _read(metadata).get("key") == key:
                    metadata.unlink(missing_ok=True)
    if process is not None:
        threading.Thread(target=process.wait, daemon=True).start()
    try:
        yield
    finally:
        connection.close()


def _serve(payload: dict) -> None:
    from ucode import gateway_proxy
    from ucode.databricks import get_databricks_token, model_services_need_subscription_relay
    from ucode.workspace import pin, split_workspace_key

    identity, key, port = payload["identity"], payload["key"], payload["port"]
    metadata = Path(payload["directory"]) / "managed-claude-relay.json"
    lock = metadata.with_suffix(".lock")
    workspace = identity["workspace"]
    host, workspace_id = split_workspace_key(workspace)
    workspace_id = identity.get("workspace_id") or workspace_id
    if workspace_id:
        pin(host, workspace_id)
    leases = 0
    lease_lock = threading.Lock()

    def lease(handler: BaseHTTPRequestHandler) -> None:
        nonlocal leases
        nonce = handler.headers.get("X-UG-Nonce", "")
        if handler.command != "GET" or len(nonce) != 64:
            handler.send_error(400)
            return
        with lease_lock:
            leases += 1
        try:
            handler.send_response(200)
            handler.send_header("X-UG-Relay-Proof", _proof(key, nonce))
            handler.end_headers()
            handler.wfile.flush()
            handler.connection.recv(1)
        except OSError:
            pass
        finally:
            with lease_lock:
                leases -= 1

    def token(force_refresh: bool) -> str:
        return get_databricks_token(workspace, identity["profile"], force_refresh=force_refresh)

    try:
        server, cache, client = gateway_proxy.start_relay_proxy(
            workspace,
            token,
            port,
            managed_claude_relay=True,
            managed_lease=lease,
            routes_to_subscription_relay=lambda model, credential: (
                model_services_need_subscription_relay(workspace, credential, [model])
            ),
        )
    except (OSError, RuntimeError) as exc:
        error = (
            f"Managed Claude relay port {port} is already in use; no agent was launched."
            if isinstance(exc, OSError)
            else "Managed Claude relay authentication failed; check Databricks login for the selected profile."
        )
        config_io.atomic_write_json(
            metadata,
            {
                "key": key,
                "error": error,
            },
        )
        return
    try:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        config_io.atomic_write_json(metadata, {"key": key, "identity": identity})
        while True:
            time.sleep(0.1)
            try:
                with _locked(lock, 0):
                    with lease_lock:
                        idle = leases == 0
                    if not idle:
                        continue
                    # Joins hold the same file lock through registration, so shutdown
                    # and a new join cannot pass each other after the idle check.
                    server.shutdown()
                    server.server_close()
                    cache.stop()
                    client.close()
                    metadata.unlink(missing_ok=True)
                    return
            except TimeoutError:
                continue
    finally:
        server.server_close()
        cache.stop()
        client.close()


def main() -> None:
    from ucode import tls

    tls.apply()
    _serve(json.load(sys.stdin))


if __name__ == "__main__":
    main()
