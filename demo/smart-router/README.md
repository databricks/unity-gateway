# Unity Gateway Smart Router demo content

Offline coding tasks for a small, invented billing project, **tinyledger**. The
`ug smart-router demo` runner uses this content to run the same tasks with routing
off and on, then compares measured cost and task outcomes. This content directory
does not call a model, require credentials, or perform network requests. It lives
in the public Unity Gateway repository and is excluded from wheel and source
distributions. Development checkouts use it in place. Published CLI releases fetch
task inputs from the matching `v<version>` tag. Official Git installs fetch
them from the installed commit recorded in `direct_url.json`.

Requires Python 3.10+ and Git (`git apply` prepares the task fixtures). There are
no third-party dependencies or installation steps. The entire clean project test
suite normally runs in well under a second.

## Layout

```text
manifest.toml                   Runner contract, metadata, task order, budgets
project/                        The only source tree copied into an agent workdir
  README.md                     Project commands and code map
  tinyledger/                   Billing library, SQLite repository, and CLI
  tests/                        Visible unittest regression suite
tasks/<id>/prompt.md             Ticket supplied to the coding agent
tasks/<id>/setup.patch           Optional patch applied before starting the agent
verifiers/_support.py            Shared trusted verifier helpers
verifiers/<id>/verify.py         Machine-readable verifier entry point
verifiers/<id>/test_hidden.py    Hidden behavioral tests, where applicable
solutions/<id>/                 Reference patches and overlay files
scripts/validate.py             Offline content self-check
```

Keep `verifiers/` and `solutions/` out of agent workdirs and prompts. The runner
fetches the verifier directory only after agents finish. Shared helpers require
fetching the **whole** `verifiers/` directory, not just one task's subdirectory.
Reference solutions are for content validation only.

## Validate

Run from this directory in a source checkout. The validator imports the CLI
manifest parser from `src/` and needs no installed UG package.

```sh
python3 -I scripts/validate.py
(cd project && python3 -m unittest discover -s tests -t .)
find project/tinyledger -name '*.py' | xargs wc -l
rg -n '^\s*(from|import) ' project verifiers scripts solutions
```

The validator parses `manifest.toml`, checks task IDs and required files, and runs
the clean project's `project_check` in a disposable copy. For each task, it applies
any setup patch, preserves an original copy, requires the unsolved verifier to
fail, applies the reference solution, and requires the solved verifier to pass.
It also checks verifier exit-code/JSON consistency and confirms neither candidate
nor original was modified by verification. All temporary copies are outside this
repository and are removed when validation completes.

Python 3.11+ uses `tomllib`. On Python 3.10 the validator warns that full TOML
parsing is skipped, then reads the literal-only subset used by the bundled
manifest; it still performs structural checks and validates every task. No TOML
package is downloaded. Extend that fallback or require 3.11+ if the manifest later
needs TOML features beyond its documented subset.

## Tasks

| ID | Kind | Expected work |
| --- | --- | --- |
| `t1-trace-setting` | Quick | Trace layered settings into `ANSWER.json`. |
| `t2-coupon-boundaries` | Quick | Write tests that catch four coupon boundary mutations. |
| `t3-fix-pagination` | Quick | Diagnose a failing test and repair invoice pagination. |
| `t4-refund-totals` | Full | Reconcile two reports after partial refunds. |
| `t5-add-dry-run` | Quick | Add an export preview and regression tests. |
| `t6-date-export` | Full | Compose inclusive date ranges with export filters. |
| `t7-rounding` | Full | Fix signed rounding and large integer precision. |
| `t8-report-queries` | Full | Eliminate repeated queries while preserving invoices and refunds. |
| `t9-atomic-refunds` | Full | Implement atomic refunds with safe retries across connections. |
| `t10-customer-statement` | Full | Add a statement command with date filtering and balance calculations. |

The quick run uses four tickets. `--all` includes all ten. For a custom set,
use `--tasks t1,t3,t9`. Every ticket starts from a fresh, independent copy.
The pagination regression is introduced by its setup patch. The manifest
declares the main models. The worker options come from the workspace recipe
at runtime. Each arm pays for one worker and one main-model review per ticket.
The `estimate_usd` values are rough per-arm planning estimates. The comparison
uses observed token usage. The runner supplies the interpreter for `{python}`.

## Verifier contract

From this content directory (`demo/smart-router/`):

```sh
python3 -I verifiers/t3-fix-pagination/verify.py \
  --workdir /absolute/path/to/candidate \
  --original /absolute/path/to/project-after-setup
```

Each verifier exits 0 for pass, 1 for fail, and emits one JSON object as its last
stdout line:

```json
{"task":"t3-fix-pagination","passed":true,"checks":[{"name":"example","ok":true,"detail":"explanation"}]}
```

Verifiers read but never modify either supplied directory. Behavioral tests run
in a temporary candidate copy in isolated Python subprocesses with bytecode
writing disabled. Each suite must complete a nonempty unittest run and report
the results. A zero exit code alone is insufficient. Each suite has a 60-second
timeout. The verifier stops remaining subprocesses in the suite’s POSIX process
group or Windows job when the suite finishes or times out.
Ambient `TINYLEDGER_*` and `TL_RETRIES` variables are removed for deterministic
test execution. No test needs a real clock, random seed, network, or service.

Content comparisons include file bytes and permission bits. They exclude `.git/`,
`__pycache__/`, `.pytest_cache/`, and `.pyc`/`.pyo` files created by the agent's normal
tooling. The setting task allows only `ANSWER.json` beyond those exclusions. Its
paths are suffix-matched, environment variables are compared as a set, and the
legacy-rule prose is checked only for non-empty text. The feature task requires
at least one added or changed `test_*.py` module under `tests/`; its hidden tests
separately establish the behavior.

This is a correctness demo, not a security sandbox or an adversarial benchmark.
Candidate Python and tests execute in subprocesses with the current user's
permissions. Use a separate OS/container sandbox if running untrusted agents;
Python `-I` is import isolation, not an authorization boundary.

## Process cleanup limitation

POSIX process-group cleanup is supported and tested, including nested verifier
and candidate-test descendants on timeout and interruption. Windows uses a new
process group and best-effort `taskkill /T`; it does not use a Windows Job Object.
Cleanup is not guaranteed after a group leader exits or a descendant detaches.
Do not rely on this demo to contain or reliably clean up arbitrary Windows
process trees. This is a demo, not a security sandbox.
