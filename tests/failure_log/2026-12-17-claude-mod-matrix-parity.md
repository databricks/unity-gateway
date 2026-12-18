- date: 2026-12-17
- test: `tests/test_flaky_plan.py::test_claude_mod_legs_mirror_ci_yml`
- kind: caught regression
- PR: #2470

The scheduled flaky-test matrix and native test environment differed from CI. Both now use the same runner and policy setting.
