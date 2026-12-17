- date: 2026-12-09
- test: `tests/test_ci_time_budgets.py::test_every_integration_matrix_variant_has_a_budget`
- kind: change detector
- PR: #2244

The Cowork desktop jobs moved from integration.yml into the reusable cowork.yml, whose leg
matrices are input defaults, so the test's lookup of `cowork-inference-*` in integration.yml
raised KeyError. The test now reads the leg names from cowork.yml's `windows_sources` and
`macos_sources` defaults.
