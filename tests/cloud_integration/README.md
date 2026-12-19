# Live `ug cloud` tests

Real Databricks Sandboxes, the installed `ug` and the Databricks CLI; no fakes. Unit coverage with a
fake CLI and SSH is in `tests/test_cloud.py`. They are not collected by the root `pytest` run and are
not wired into CI, because they bill a workspace and need an authenticated CLI profile.

## Run

Requires the Databricks CLI 1.29.0 or newer, OpenSSH, and an authenticated profile for a workspace you
are allowed to create Sandboxes in. Name the profile explicitly; no profile is ever picked for you.

```bash
UG_CLOUD_IT_PROFILE=<profile> UG_CLOUD_IT_UG=$(command -v ug) \
  uv run pytest -c tests/cloud_integration/pytest.ini --confcutdir=tests/cloud_integration \
  tests/cloud_integration -v
```

Without `UG_CLOUD_IT_PROFILE` every test is skipped. Other settings:

| Variable | Meaning |
|---|---|
| `UG_CLOUD_IT_UG` | `ug` under test; defaults to `ug` on `PATH` |
| `UG_CLOUD_IT_RELEASE` | release the explicit `--ug-version` test pins (default `0.2.5`) |
| `UG_CLOUD_IT_DATABRICKS_CONFIG` | CLI config holding the profile (default `~/.databrickscfg`) |

A whole run creates 6 Sandboxes: one shared by the launch-option tests, and
one each for the headless round trip, the failed-task cleanup and the lifecycle test, plus one
per agent for detached sessions. The last two tests resume from a fresh HOME, verify the
answer and a follow-up, then use UG to delete the Sandbox and its saved session records.

## Isolation and cleanup

- `ug` and the CLI run with a fresh `HOME` that holds only the named profile, so your ug state,
  resume pointers and other profiles are neither read nor changed. The CLI's OAuth token cache is linked in.
- A session fixture lists Sandboxes before the run. At the end, however it ends, it deletes the
  Sandboxes this run created (those it made with the CLI, and those a launch reported as `Sandbox: <id>`
  without `--id`) and fails the session if one remains. A new `ug-cloud-*` Sandbox it did not create is
  reported, never deleted, since a concurrent launch could own it.
- A machine whose installed ug policy is for another workspace refuses launches for this profile
  (see [Coding agent configuration](../../docs/cloud.md#coding-agent-configuration)); run from a machine
  that is unmanaged or managed for the same workspace.

## Conventions

The tests follow `tests/AGENTS.md`'s integration rules: subprocesses only, no mocks, no application
imports, random short ids, bounded process time, assertions on observable behavior, and no
retries. A Codex-disabled workspace is the single skip, and only on the launcher's own refusal message.

## Plugging into CI

A workflow could export `UG_CLOUD_IT_PROFILE` after writing a profile for a service principal that may
create Sandboxes (`databricks auth` or a `DATABRICKS_CONFIG_FILE` from a secret), then run the command
above. This repository has no such workflow today and none was added.
