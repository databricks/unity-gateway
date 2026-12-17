- date: 2026-12-17
- test: `tests/test_smart_router_demo_runner.py::test_runner_real_subprocesses_parallel_and_deferred_verification`
- kind: caught regression
- PR: pending

New demo subprocesses expected decoded stdout but did not request text mode. Explicit text mode now uses the shared cross-platform UTF-8 defaults for git output, probes and verifier results.
