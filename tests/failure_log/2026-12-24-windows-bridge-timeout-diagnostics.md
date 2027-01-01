- date: 2026-12-24
- test: `tests/test_codex_desktop_controls.py`, `tests/test_codex_desktop_controls_recovery.py` in Windows unit shards 40/64 and 29/64
- kind: pending investigation
- PR: #2683

Both owning Windows shards exceeded the existing ten-minute job limit; other
Windows shards and Linux units completed. Ordinary logs have no blocked node or
stack, and cancellation skipped existing artifact upload. Retain diagnostics on
cancellation and request pytest thread stacks after sixty seconds without
terminating or skipping tests. Existing lifecycle output contains only phase
timings. Read/close teardown ordering is a hypothesis awaiting actual stacks;
no production fix, timeout increase or coverage-gate change is asserted.
