- date: 2026-12-23
- test: `tests/test_cowork_routing.py::test_spawn_validation_timeout_is_not_retried`
- kind: caught regression
- PR: this pull request

CI run 51450335137, Windows shard 32/64, returned the spawn timeout at 219 ms
with no cached verdict; its deadline worker cached a timeout and disabled routing
before joining at 235 ms. Spawn validation was recognized only when its supplied
timeout was strictly below the full validation timeout. Deadline subtraction can
produce an equal or slightly larger budget when the clock has not advanced.

Recognize the supplied spawn budget by its presence, not its magnitude. A spawn
timeout leaves both verdict and session controls untouched so another spawn can
validate again. Session-start and explicit-on checks still cache their failures.
Real-loopback regressions cover equal and slightly larger budgets, a later
successful validation, and unchanged explicit-on timeout persistence without
replacing application functions or clocks.
