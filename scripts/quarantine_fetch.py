"""Fetch the active flaky-test quarantine list from the Lakebase Postgres quarantine table.

Runs once per CI run (the `quarantine-list` job): mints a one-hour Lakebase credential for
the CI Databricks identity (M2M OAuth preferred, else the static bearer the integration tests
use), runs one read-only psql query, and writes the JSON file the unit shards read. It exits 0
with an empty list on a missing credential, a fork PR, or any error so the quarantine can
never fail a build. The Scheduled Flaky Test Runs workflow (scheduled-flaky-tests.yml) passes
`--required` instead: there an empty run must never look like a pass, so a failed fetch fails
the run. See docs/flaky-test-quarantine.md.
"""

from __future__ import annotations

import argparse
import base64
import csv
import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

if __package__:
    from scripts.ci_http_retry import retry_on_dns_failure
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from ci_http_retry import retry_on_dns_failure
    finally:
        sys.path.pop(0)

# The table keys rows by (repo, branch, test_id); CI always consumes main's rows, whatever
# ref the run itself is on (the automation only maintains main's, docs/flaky-test-quarantine.md).
QUERY = (
    "SELECT test_id, reason, failing_lanes FROM {table} "
    "WHERE repo = :'repo' AND branch = :'branch' AND active"
)
DEFAULT_BRANCH = "main"
TIMEOUT_SECONDS = 15
PSQL_ATTEMPTS = 3


def retry_on_timeout(call, attempts=PSQL_ATTEMPTS, sleep=None):
    """Run a read-only psql call, retrying TimeoutExpired with 2s/4s backoff: a timed-out
    read has no side effects, so rerunning it is always safe."""
    if sleep is None:
        sleep = time.sleep
    for attempt in range(1, attempts + 1):
        try:
            return call()
        except subprocess.TimeoutExpired:
            if attempt == attempts:
                raise
            print(f"quarantine: psql timed out (attempt {attempt} of {attempts}), retrying")
            sleep(2 * attempt)


def workspace_base(host: str) -> str:
    parsed = urlparse(host if "://" in host else f"https://{host}")
    return f"https://{parsed.netloc}"


def _json_request(stage: str, request) -> dict:
    """One HTTP call, logged as `stage -> status` so a CI failure pinpoints the failing call.
    On an HTTP error only the structured error_code/message from the body is logged (never
    tokens or raw bodies)."""

    def _error_excerpt(error: urllib.error.HTTPError) -> str:
        try:
            body = json.loads(error.read().decode("utf-8", "replace"))
        except (OSError, ValueError):
            return ""
        if not isinstance(body, dict):
            return ""
        fields = [str(body[key]) for key in ("error_code", "message") if body.get(key)]
        return " ".join(fields)[:200]

    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310
            body = json.load(response)
    except urllib.error.HTTPError as error:
        excerpt = _error_excerpt(error)
        raise ValueError(
            f"{stage} -> HTTP {error.code}{f': {excerpt}' if excerpt else ''}"
        ) from None
    print(f"quarantine: {stage} -> {response.status}")
    return body


def mint_workspace_token(env: dict[str, str], source: str) -> str:
    """An access token for the workspace that owns the Lakebase project. `m2m` exchanges the
    service principal credentials at the workspace token endpoint; `bearer` reuses the static
    token the integration tests use."""
    bearer = env.get("DATABRICKS_BEARER", "").strip()
    if source == "bearer":
        return bearer
    base = workspace_base(env["LAKEBASE_WORKSPACE_HOST"])
    request = urllib.request.Request(
        f"{base}/oidc/v1/token",
        data=b"grant_type=client_credentials&scope=all-apis",
        headers={
            "Authorization": "Basic "
            + base64.b64encode(
                f"{env['DATABRICKS_CLIENT_ID']}:{env['DATABRICKS_CLIENT_SECRET']}".encode()
            ).decode(),
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    # A DNS failure precedes the request; every other failure stays single-attempt.
    body = retry_on_dns_failure(lambda: _json_request("POST /oidc/v1/token (m2m)", request))
    return body["access_token"]


def identity_name(base: str, token: str) -> str:
    """The CI identity's SCIM userName: a user's email or a service principal's application ID.
    Doubles as the Lakebase Postgres username, and printed once so the first CI run shows
    exactly which role needs the read grant (docs/flaky-test-quarantine.md)."""
    request = urllib.request.Request(
        f"{base}/api/2.0/preview/scim/v2/Me",
        headers={"Authorization": f"Bearer {token}"},
    )
    return _json_request("GET /api/2.0/preview/scim/v2/Me", request)["userName"]


def mint_pg_password(base: str, token: str, endpoint: str) -> str:
    """A one-hour Lakebase OAuth token used as the psql password."""
    request = urllib.request.Request(
        f"{base}/api/2.0/postgres/credentials",
        data=json.dumps({"endpoint": endpoint}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    return retry_on_dns_failure(
        lambda: _json_request("POST /api/2.0/postgres/credentials", request)
    )["token"]


def parse_lanes(value: str) -> list[str]:
    """Read a psql --csv text[] cell: `{cowork-macos,cowork-windows}`, `{}` when empty and an
    empty cell when NULL. Lane names are comma-free slugs, so brace stripping suffices."""
    value = value.strip()
    if not value or value == "{}":
        return []
    return [lane.strip() for lane in value.strip("{}").split(",") if lane.strip()]


def parse_rows(csv_text: str) -> list[dict[str, object]]:
    """Return [{test_id, reason, failing_lanes}] from psql --csv output (one header row).

    `failing_lanes` feeds the Scheduled Flaky Test Runs planner; the pytest plugin and the
    Cowork flag script read only test_id and reason and ignore the extra key."""
    rows = list(csv.reader(io.StringIO(csv_text)))
    if rows and rows[0] == ["test_id", "reason", "failing_lanes"]:
        rows = rows[1:]
    return [
        {
            "test_id": row[0],
            "reason": row[1] or "no reason recorded",
            "failing_lanes": parse_lanes(row[2]) if len(row) > 2 else [],
        }
        for row in rows
        if row and row[0]
    ]


def run_query(
    env: dict[str, str], user: str, password: str, attempts: int = PSQL_ATTEMPTS
) -> list[dict[str, object]]:
    """One read-only psql query; the repo is a psql variable, never interpolated into the SQL.
    The query goes over stdin because psql only expands :'var' in stdin/-f input, not in -c."""
    command = [
        "psql",
        "--csv",
        "--host",
        env["LAKEBASE_PG_HOST"],
        "--port",
        env.get("LAKEBASE_PG_PORT", "5432"),
        "--dbname",
        env["LAKEBASE_PG_DATABASE"],
        "--username",
        user,
        "--set",
        f"repo={env['QUARANTINE_REPO']}",
        "--set",
        f"branch={env.get('QUARANTINE_BRANCH') or DEFAULT_BRANCH}",
    ]

    # Runs in the ubuntu-only quarantine-list job with stdlib only, before UG is installed.
    # libpq defaults to sslmode=prefer, which an active MITM could downgrade to plaintext and
    # capture the minted token; require TLS for this connection.
    def _attempt():
        return subprocess.run(  # noqa: TID251
            command,
            input=QUERY.format(table=env["QUARANTINE_TABLE"]),
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            env={**os.environ, "PGPASSWORD": password, "PGSSLMODE": "require"},
            check=False,
        )

    result = retry_on_timeout(_attempt, attempts=attempts)
    if result.returncode != 0:
        raise ValueError(
            f"psql on {env['LAKEBASE_PG_HOST']} -> exit {result.returncode}: {result.stderr.strip()}"
        )
    print(f"quarantine: psql on {env['LAKEBASE_PG_HOST']} -> exit {result.returncode}")
    return parse_rows(result.stdout)


def fetch(env: dict[str, str], psql_attempts: int = PSQL_ATTEMPTS) -> list[dict[str, object]]:
    """The whole chain, tried once per credential source (m2m first, then the static bearer)
    so a workspace the service principal cannot reach still works with the bearer."""
    host = env["LAKEBASE_WORKSPACE_HOST"]
    base = workspace_base(host)
    print(f"quarantine: workspace {host}")
    sources = []
    if (
        env.get("DATABRICKS_CLIENT_ID", "").strip()
        and env.get("DATABRICKS_CLIENT_SECRET", "").strip()
    ):
        sources.append("m2m")
    if env.get("DATABRICKS_BEARER", "").strip():
        sources.append("bearer")
    if not sources:
        raise ValueError("no Databricks credentials in this run (fork PR or unset secrets)")
    failures = []
    for source in sources:
        try:
            print(f"quarantine: credential source: {source}")
            token = mint_workspace_token(env, source)
            # Print the identity as soon as it is known, before anything can fail later.
            user = env.get("LAKEBASE_PG_USER", "").strip() or identity_name(base, token)
            print(f"quarantine: CI identity {user} on {host}")
            password = mint_pg_password(base, token, env["LAKEBASE_ENDPOINT"])
            return run_query(env, user, password, psql_attempts)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(f"quarantine: {source} credential chain failed: {type(error).__name__}: {error}")
            failures.append(error)
    raise failures[-1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output")
    parser.add_argument(
        "--required",
        action="store_true",
        help="fail the run when the list cannot be fetched (Scheduled Flaky Test Runs; "
        "an empty run must not look like a pass)",
    )
    args = parser.parse_args(argv)
    tests: list[dict[str, object]] = []
    # Fail-open runs skip the psql retries: an empty quarantine list is acceptable there, so
    # a Lakebase outage should cost one 15s timeout, not minutes of retries.
    psql_attempts = PSQL_ATTEMPTS if args.required else 1
    try:
        tests = fetch(dict(os.environ), psql_attempts)
        print(f"quarantine: {len(tests)} active quarantined test(s)")
    except (
        OSError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
        urllib.error.URLError,
    ) as error:
        if args.required:
            print(f"quarantine: fetch failed, failing the run: {type(error).__name__}: {error}")
            return 1
        # Fail open: an unreachable table must not block CI.
        print(f"quarantine: fetch failed, continuing with none: {type(error).__name__}: {error}")
    with open(args.output, "w", encoding="utf-8") as output:
        json.dump({"tests": tests}, output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
