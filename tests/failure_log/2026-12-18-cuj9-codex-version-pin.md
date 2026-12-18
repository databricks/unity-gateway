- date: 2026-12-18
- test: `tests/test_flaky_plan.py::test_cuj_codex_pins_mirror_integration_yml`
- kind: caught regression
- PR: #2537

The CUJ9 Codex version pin was added to the integration workflow but not its
flaky-test planner. The planner now selects the same Codex version for CUJ9.
