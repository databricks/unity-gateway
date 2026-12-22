# Flaky-test quarantine

A quarantined test is skipped in normal CI so a known-flaky case stops blocking merges. An
automation owns the list: it quarantines a test that fails in at least 2 of the last 10 completed
`main` CI runs (threshold 2/10). This document describes the mechanism and how to edit the list by hand.

## How it works

- The list lives in the Lakebase Postgres table `quarantined_tests` in project `ug-ci`
  (workspace [eng-ml-inference-team-us-east-1](https://eng-ml-inference-team-us-east-1.cloud.databricks.com),
  branch `production`, database `databricks_postgres`). CI reads rows with
  `repo = <this repo>`, `branch = main` and `active = true`. Open it directly with
  `databricks psql --project ug-ci` (see the
  [Lakebase docs](https://docs.databricks.com/aws/en/oltp/projects/authentication)).
- The `quarantine-list` job in `.github/workflows/ci.yml` runs `scripts/quarantine_fetch.py` once per
  run and uploads the `quarantine-list` artifact. It is a job of its own so the unit shards, which run
  PR code, never hold credentials. The script mints a one-hour Lakebase credential with the CI
  Databricks identity (M2M OAuth from the `E2E_ADMIN_SP_CLIENT_ID`/`E2E_ADMIN_SP_CLIENT_SECRET`
  secrets when available, else the static `DATABRICKS_BEARER` the integration tests use), asks
  `SCIM /Me` who it is, prints that identity (it is the Postgres username), and runs one read-only
  `psql` query. With no secrets (fork PRs) or on any error it writes an
  empty list and CI runs every test (fail open). Each row's `failing_lanes` ride along in the
  artifact for the recovery workflow's planner.
- Every CI job that runs pytest downloads the artifact (`Download the quarantine list`, `continue-on-error`)
  to `$RUNNER_TEMP/quarantine/quarantine.json`; the plugin `tests/quarantine.py` reads
  `UG_QUARANTINE_FILE`, else that path, and marks matching cases `skip` with reason
  `quarantined (flaky): <reason>`. Cases are skipped, not deselected, so reports that count cases
  (`scripts/unit_test_times.py`, `tests.live_shard verify`) still see each once.
- `test_id` is the repo-relative path from the repository root plus the pytest node tail,
  whatever the pytest rootdir is, e.g. `tests/integration/test_installation.py::test_x` or
  `tests/test_e2e.py::TestGeminiLaunch::test_launch_gemini_per_model[param]`.
- The Cowork desktop lanes are UI automation scripts, not pytest, so the plugin never sees
  them. Their jobs (`cowork-inference-windows`, `cowork-build-wheels`,
  `cowork-inference-macos`, `cowork-inference-staging`) live in the shared
  `.github/workflows/cowork.yml`, which `integration.yml` calls for every CI run type and
  the Scheduled Flaky Test Runs workflow calls with `strict: true`. They download the same
  artifact and run `scripts/cowork_quarantine.py`, which maps `cowork::` ids onto
  `steps.quarantine.outputs` flags. In CI a quarantined check keeps running (its evidence
  still uploads) but its `Assert Cowork …` steps carry `continue-on-error`, so it cannot
  fail any CI run — the scheduled main runs included. The ids are:
  - `cowork::windows::<source.id>::<check>`, one per assert step — checks `inference`,
    `file`, `skill`, `mcp`, `routing` — with the source ids of the Windows matrix
    (`databricks`, `anthropic-relay`);
  - `cowork::macos::<source.id>::<check>`, one per assert step of each consolidated
    per-source leg — checks `file`, `skill`, `mcp`, `routing-on`, `routing-off`; the
    `file` id also covers the inference step, whose run work is the folded-in file
    check — with the source ids `databricks`, `databricks-gpt`, `databricks-oss`,
    `anthropic`, `anthropic-relay`;
  - `cowork::staging::anthropic::<check.id>` per matrix leg, with check ids
    `inference-skill`, `file`, `mcp`.

## Coverage

| Suite | Plugin loaded by | List reaches it by |
| --- | --- | --- |
| Unit shards (Linux, Windows) | root `conftest.py` | download step, `UG_QUARANTINE_FILE` exported |
| Agent launch tests (`tests/test_e2e.py`) | root `conftest.py` | download step, default path |
| Claude mod (`tests/native_claude`) | root `conftest.py` | download step, default path |
| Integration (`scripts/run_integration.py`, `live-steps` action and direct lanes) | `tests/integration/conftest.py` | download step; `run_integration.py` forwards `UG_QUARANTINE_FILE` into the isolated pytest |
| CUJs (`tests/e2e_cuj`, `dedicated-cuj`) | `tests/e2e_cuj/conftest.py` | download step, default path |
| Cowork desktop tasks (Windows, macOS, staging) | no plugin — `scripts/cowork_quarantine.py` | download step; `Check Cowork quarantine` step turns ids into `continue-on-error` flags (shared `cowork.yml`) |
| Scheduled Flaky Test Runs (`scheduled-flaky-tests.yml`) | inverted plugin mode (`UG_QUARANTINE_ONLY`); Cowork lanes run unsoftened | own fail-closed `Quarantine list` fetch; `scripts/flaky_plan.py` routes ids and Cowork legs (see below) |

`run_integration.py` normally fails on any skipped test. It now tolerates skips whose JUnit message
starts with `quarantined (flaky):`; every other skip still fails the run.

Not covered: `harness-latest.yml` and `publish-skills-test.yml` run pytest in separate workflows
that have no `quarantine-list` job, and `integration-advisory.yml` and `fork-integration.yml` call
the integration lanes without one. There the download fails open, so every test runs.

## Recovery lane: Scheduled Flaky Test Runs

Every CI run type — PR, merge-group, manual and the hourly main schedule — applies the skips
alike; the schedule is no longer special-cased. Quarantined tests run for real only in the
**Scheduled Flaky Test Runs** workflow (`.github/workflows/scheduled-flaky-tests.yml`), which
runs every 30 minutes on `main` plus manual dispatch:

- Its `Quarantine list` job fetches with `--required`: a failed fetch fails the run, because
  an empty run must never look like a pass. An empty list (nothing quarantined) skips every
  lane cheaply and the run stays green.
- `scripts/flaky_plan.py` routes each quarantined id to every lane that runs it today:
  - Unit tests and the Claude mod suite on their `ci.yml` legs, `tests/test_e2e.py` launch
    tests on the agent lanes their classes belong to (Linux and Windows, as `e2e-shards`).
  - `tests/integration/` and `tests/e2e_cuj/` ids by collection: the planner loads every
    node's markers with `pytest -p scripts.marker_dump --collect-only` — under the same
    ini and confcutdir the lanes collect with — and maps the id to every lane whose
    `-m` expression selects it, with that lane's OS constraints (Windows-deselected
    modules and nodes, desktop-app modules). The integration lanes run through the shared
    `live-steps` action with `--tests-file` (exact node ids in the lane's own runner,
    versions, workspace and secrets); the managed, desktop-app, headless, installation and
    per-file CUJ lanes keep their own step lists, as in `integration.yml`.
  - Cowork checks to the leg (platform, source) that carries them, whose matrices live in
    the shared `cowork.yml` (see above); only the legs with a quarantined check run.
- Pytest lanes run exactly the quarantined node ids with `UG_QUARANTINE_ONLY=1`, which
  inverts `tests/quarantine.py`: everything not quarantined is deselected and the
  quarantined cases run without skip markers, so their PASS/FAIL is real evidence. Each
  lane requires the quarantine artifact; a recovery pytest session fails on skips,
  deselected quarantined cases, or no test execution. The variable is claimed by exactly
  the lane's own pytest session (its xdist workers receive the decision through `workerinput`);
  a nested pytest a test starts never inherits it and keeps the skip policy, so a quarantined
  test can assert on a nested run's exit code. JUnit artifacts keep stable `flaky-*` names (`flaky-unit-<OS>`, `flaky-e2e-<agent>-<OS>`,
  `flaky-claude-mod-<version>`, `flaky-integration-<lane>-<OS>`, `flaky-managed-<lane>`,
  `flaky-managed-opencode`, `flaky-codex-desktop-<OS>`, `flaky-headless-windows`,
  `flaky-installation[-windows]`, `flaky-cuj-<file>`); the Pi launch lane additionally uploads
  `flaky-pi-launch-diagnostics-<OS>`, launch diagnostics only with no JUnit.
- The Cowork call (`strict: true`) runs the same jobs, steps and names as required CI
  but unsoftened, and a leg runs only its quarantined checks plus the journeys they
  depend on: each `Assert Cowork …` step is gated on its quarantine flag, and a failed
  prerequisite journey leaves the dependent checks skipped (UNKNOWN), never FAIL. A
  prerequisite journey whose own check is not quarantined runs with continue-on-error, so
  its failure does not turn the run red without evidence for any quarantined id.
- Backlog is bounded: the concurrency group keeps at most one running and one pending run
  (a Cowork leg can outlast the 30-minute cadence; the next tick waits), and every job
  carries a `timeout-minutes` ceiling.
- A quarantined id that no lane runs (a stale row) is flagged with `::error::` and fails
  the run in the `flaky-unrouted` job, so it can never silently count as a passing recovery
  run; the planner itself still succeeds, so the other quarantined tests keep their lanes.
- Recovery lanes pass `--reruns 0` (`run_integration.py` adds it for `--tests-file`), so a
  fail-then-pass on rerun is a FAIL, not a recovery.
- Strict Cowork legs fail if the quarantine list cannot be downloaded, since every check
  would otherwise skip and the leg pass with no evidence.

The old flow — reading recovery evidence from `event=schedule` runs of `ci.yml` — no longer
exists: those runs skip quarantined tests and soften Cowork checks exactly like PR runs do.

## Manual edits

Connect with the CLI-minted credential as the Postgres password (SSL is required, and the
username is your Databricks email; tokens live one hour):

```bash
databricks postgres generate-database-credential \
  projects/ug-ci/branches/production/endpoints/primary --profile eng-ml-inference --output json \
  | jq -r .token > /tmp/pg-token   # or paste it into PGPASSWORD yourself
PGPASSWORD=$(cat /tmp/pg-token) psql "host=ep-jolly-lab-d2fu17n9-pooler.database.us-east-1.cloud.databricks.com \
  port=5432 dbname=databricks_postgres user=<you>@databricks.com sslmode=require"
```

The table's primary key is `(repo, branch, test_id)`, so quarantine is an upsert:

```sql
-- Quarantine
INSERT INTO quarantined_tests
  (repo, branch, test_id, active, quarantined_at, reason, last_evaluated_at, updated_by)
VALUES ('databricks/unity-gateway', 'main', 'tests/test_x.py::TestY::test_z', true,
        current_timestamp, 'manual: <why>', current_timestamp, '<your-name>')
ON CONFLICT (repo, branch, test_id) DO UPDATE SET
  active = true, reason = EXCLUDED.reason, last_evaluated_at = EXCLUDED.last_evaluated_at,
  updated_by = EXCLUDED.updated_by;

-- Un-quarantine
UPDATE quarantined_tests
SET active = false, unquarantined_at = current_timestamp, updated_by = '<your-name>'
WHERE repo = 'databricks/unity-gateway' AND branch = 'main' AND test_id = 'tests/test_x.py::TestY::test_z';
```

## Roles and grants

The Postgres role for a Databricks identity is its email (users) or application ID (service
principals). The project owner's role exists already; other identities need one via the
`databricks_auth` extension (run once per identity, connected as the owner):

```sql
CREATE EXTENSION IF NOT EXISTS databricks_auth;
SELECT databricks_create_role('<email-or-application-id>', 'SERVICE_PRINCIPAL');  -- or 'USER'

-- read-only, what the CI fetcher needs
GRANT CONNECT ON DATABASE databricks_postgres TO "<email-or-application-id>";
GRANT USAGE ON SCHEMA public TO "<email-or-application-id>";
GRANT SELECT ON quarantined_tests TO "<email-or-application-id>";

-- the automation additionally writes (no DELETE)
GRANT SELECT, INSERT, UPDATE ON quarantined_tests TO "<automation-application-id>";
```

The first `Quarantine list` CI run logs `CI identity <name> on <host>`; grant that name. The
Lakebase location (workspace host, endpoint, pooler host, database, table) is set once, in the
plain env of the `quarantine-list` job in `.github/workflows/ci.yml`.
