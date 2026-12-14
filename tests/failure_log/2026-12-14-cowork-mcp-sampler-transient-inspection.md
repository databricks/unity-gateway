- date: 2026-12-14
- test: `tests/test_cowork_backend_observer.py::test_startup_sampler_recovers_transient_process_inspection[exit-ps]`
- kind: test bug
- PR: #2378

A transient `ps` or `lsof` failure ended the test harness's startup sampler before
Desktop could connect to the warmed backend. The regression test against the observer
at `f7e3caa` stayed `unavailable` with one sample after a nonzero `ps` exit, despite a
matching backend on the next inspection. This is a harness fix; product code is unchanged.

Retry inspection OS errors, timeouts and unsuccessful exits within the original
60-second deadline, clipping subprocess timeouts and waits to remaining time. Unsupported
platforms, missing tools, invalid inputs and absent warm-backend evidence remain terminal.
Component tests cover both commands recovering, persistent failure reaching the deadline,
terminal prerequisites and stop discarding an in-flight result. Owned-launch tests also
exercise sampler creation/cleanup and keep only the replacement launch's backend evidence.
