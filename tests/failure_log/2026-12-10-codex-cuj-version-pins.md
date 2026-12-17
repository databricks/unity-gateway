- date: 2026-12-10
- test: `tests/test_flaky_plan.py::test_cuj_codex_pins_mirror_integration_yml`, `tests/test_ci_time_budgets.py::test_every_dynamic_ci_shard_has_a_budget`
- kind: test bug
- PR: #2247

CUJ3's workflow pin differed from the recovery planner and also upgraded unrelated
catalog tests. Keep the routed usage journey in its own class in the existing CUJ7
lane, which already uses Codex 0.171.0. Catalog journeys retain the requested version.
This avoids a new shard and preserves the existing workflow time limits.
