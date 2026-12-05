"""Mint or revoke the short-lived PAT behind the Desktop jobs' `desktop-ci` profile.

Desktop starts MCP connectors with a near-empty environment, so the job's bearer never reaches
UG's connector proxy. A PAT profile in ~/.databrickscfg is read from disk instead, as a user's
CLI login would be. `create` mints the PAT with the job's DATABRICKS_BEARER or
DATABRICKS_BEARER_COMMAND and writes the profile; `revoke` deletes it. Only the token id is kept in STATE.
"""

import argparse
import http.client
import json
import os
import queue
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from ucode.databricks import get_databricks_token


def _load_transport_classifier():
    # The helpers also run as standalone scripts with only this directory on sys.path.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        from ci_http_retry import is_transient_transport
    finally:
        sys.path.pop(0)
    return is_transient_transport


_is_transient_transport = _load_transport_classifier()


LIFETIME_SECONDS = 2 * 60 * 60
COMMENT = "ug-ci-cowork-desktop"
REVOKE_ATTEMPTS = 3
REVOKE_TOTAL_TIMEOUT = 45.0
REVOKE_ATTEMPT_TIMEOUT = 10.0


class RevokeRequestError(Exception):
    pass


def call(path, payload, *, deadline=None):
    workspace = os.environ["UCODE_TEST_WORKSPACE"].rstrip("/")
    request = urllib.request.Request(
        f"{workspace}{path}",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {get_databricks_token(workspace)}",
            "Content-Type": "application/json",
        },
    )
    timeout = 30.0 if deadline is None else min(REVOKE_ATTEMPT_TIMEOUT, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError("Revoke deadline expired")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def create(config, profile, state):
    created = call(
        "/api/2.0/token/create", {"lifetime_seconds": LIFETIME_SECONDS, "comment": COMMENT}
    )
    state.write_text(created["token_info"]["token_id"])
    workspace = os.environ["UCODE_TEST_WORKSPACE"].rstrip("/")
    config.write_text(
        f"[{profile}]\nhost = {workspace}\nauth_type = pat\ntoken = {created['token_value']}\n"
    )
    if os.name != "nt":
        config.chmod(0o600)
    # Let the job redact the new credential from its evidence.
    print(created["token_value"])


def _token_not_found(error, token_id):
    if error.code not in (400, 404):
        return False
    try:
        body = json.loads(error.read() or b"{}")
    except ValueError:
        return False
    return (
        isinstance(body, dict)
        and body.get("error_code") == "RESOURCE_DOES_NOT_EXIST"
        and body.get("message") == f"No valid token with ID {token_id} found."
    )


def _transport_failure(error):
    if isinstance(error, urllib.error.URLError):
        detail = f"URLError ({type(error.reason).__name__})"
        reason = error.reason
    else:
        detail = type(error).__name__
        reason = error
    # Runner DNS outages can surface as EAI_NONAME; other resolver errors stay fail-fast.
    dns_outage = isinstance(reason, socket.gaierror) and reason.errno == socket.EAI_NONAME
    return dns_outage or _is_transient_transport(error), detail


def _revoke_with_retries(token_id, deadline, progress):
    detail = "TimeoutError (deadline)"
    for attempt in range(1, REVOKE_ATTEMPTS + 1):
        if time.monotonic() >= deadline:
            break
        progress[0] = attempt
        try:
            call("/api/2.0/token/delete", {"token_id": token_id}, deadline=deadline)
            return
        except urllib.error.HTTPError as error:
            try:
                # An earlier attempt may have deleted the token before its response was dropped.
                missing = attempt > 1 and _token_not_found(error, token_id)
            except (urllib.error.URLError, OSError, http.client.IncompleteRead) as read_error:
                retry, detail = _transport_failure(read_error)
            else:
                if missing:
                    return
                retry = error.code == 429 or 500 <= error.code < 600
                detail = f"HTTPError (HTTP {error.code})"
            finally:
                error.close()
        except (urllib.error.URLError, OSError, http.client.IncompleteRead) as error:
            retry, detail = _transport_failure(error)
        if not retry or attempt == REVOKE_ATTEMPTS:
            raise RevokeRequestError(
                f"Revoking the Desktop PAT failed after {attempt} attempt(s): {detail}"
            ) from None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(2 * attempt, remaining))
    raise RevokeRequestError(
        f"Revoking the Desktop PAT failed after {progress[0]} attempt(s): {detail}"
    ) from None


def revoke(state):
    if not state.exists():
        return
    token_id = state.read_text().strip()
    deadline = time.monotonic() + REVOKE_TOTAL_TIMEOUT
    progress = [0]
    result = queue.Queue(maxsize=1)

    def request():
        try:
            _revoke_with_retries(token_id, deadline, progress)
            result.put(None)
        except RevokeRequestError as error:
            result.put(str(error))
        except Exception as error:
            result.put(
                f"Revoking the Desktop PAT failed after {progress[0]} attempt(s): "
                f"{type(error).__name__}"
            )

    # Socket timeouts alone do not bound DNS, bearer lookup, or a slow response body.
    worker = threading.Thread(target=request, daemon=True)
    worker.start()
    worker.join(max(0, deadline - time.monotonic()))
    if worker.is_alive():
        raise RuntimeError(
            f"Revoking the Desktop PAT failed after {progress[0]} attempt(s): TimeoutError (deadline)"
        )
    failure = result.get_nowait()
    if failure is not None:
        raise RuntimeError(failure)
    state.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("create", "revoke"))
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--profile", default="desktop-ci")
    args = parser.parse_args()
    if args.action == "create":
        create(args.config, args.profile, args.state)
    else:
        revoke(args.state)


if __name__ == "__main__":
    sys.exit(main())
