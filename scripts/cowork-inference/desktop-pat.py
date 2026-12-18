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
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from ucode.databricks import get_databricks_token


def _load_ci_http_retry():
    # The helpers also run as standalone scripts with only this directory on sys.path.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        import ci_http_retry
    finally:
        sys.path.pop(0)
    return ci_http_retry


_ci_http_retry = _load_ci_http_retry()
_is_transient_transport = _ci_http_retry.is_transient_transport
_retry_dns_only = _ci_http_retry.retry_on_dns_failure


LIFETIME_SECONDS = 2 * 60 * 60
COMMENT = "ug-ci-cowork-desktop"
REVOKE_ATTEMPTS = 3
REVOKE_TOTAL_TIMEOUT = 45.0
REVOKE_ATTEMPT_TIMEOUT = 10.0


class RevokeRequestError(Exception):
    pass


def create_diagnostic(phase, started, **fields):
    print(
        "desktop-pat-create "
        + json.dumps(
            {
                "phase": phase,
                "elapsedSeconds": round(time.monotonic() - started, 2),
                **fields,
            }
        ),
        file=sys.stderr,
        flush=True,
    )


def call(path, payload, *, deadline=None):
    workspace = os.environ["UCODE_TEST_WORKSPACE"].rstrip("/")
    started = time.monotonic()
    creating = path == "/api/2.0/token/create"
    if creating:
        create_diagnostic("bearer_lookup", started)
    bearer = get_databricks_token(workspace)
    if creating:
        create_diagnostic("http_request", started)
    request = urllib.request.Request(
        f"{workspace}{path}",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
        },
    )
    timeout = 30.0 if deadline is None else min(REVOKE_ATTEMPT_TIMEOUT, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError("Revoke deadline expired")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if creating:
            create_diagnostic("response_body", started)
        return json.load(response)


def create(config, profile, state):
    # DNS failure precedes the request; other failures may already have minted a token.
    started = time.monotonic()
    attempt = 0

    def request():
        nonlocal attempt
        attempt += 1
        create_diagnostic("attempt", started, attempt=attempt)
        try:
            return call(
                "/api/2.0/token/create", {"lifetime_seconds": LIFETIME_SECONDS, "comment": COMMENT}
            )
        except Exception as exc:
            create_diagnostic("failed", started, attempt=attempt, errorType=type(exc).__name__)
            raise

    created = _retry_dns_only(request)
    create_diagnostic("persist", started, attempt=attempt)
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
    else:
        detail = type(error).__name__
    return _is_transient_transport(error), detail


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


def record_revoke_timeout(state, worker, attempt):
    # Keep only code locations: locals, source lines and paths may contain credentials.
    diagnostic = {"event": "desktop_pat_revoke_timeout", "attempt": attempt, "frames": []}
    for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
        value = os.environ.get(key, "")
        diagnostic[key.lower()] = (
            value if value.isascii() and value.isdecimal() and len(value) <= 20 else None
        )
    try:
        frame = sys._current_frames().get(worker.ident)
        while frame is not None and len(diagnostic["frames"]) < 16:
            diagnostic["frames"].append(
                {"function": frame.f_code.co_name[:80], "line": frame.f_lineno}
            )
            frame = frame.f_back
        diagnostic["truncated"] = frame is not None
    except Exception:
        diagnostic["capture_failed"] = True
    try:
        state.with_name(state.name + ".diagnostics.json").write_text(
            json.dumps(diagnostic), encoding="utf-8"
        )
    except Exception:
        pass  # Diagnostic collection must not replace the revocation failure.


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
        record_revoke_timeout(state, worker, progress[0])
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
