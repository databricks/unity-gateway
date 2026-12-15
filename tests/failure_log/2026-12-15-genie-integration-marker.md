- date: 2026-12-15
- test: `tests/test_integration_contract.py::test_live_integration_cases_belong_to_exactly_one_ci_agent`
- kind: test bug
- PR: #2414

The opt-in Genie test was marked for the CI live lanes even though Genie is not a CI agent. The test was later replaced by isolated configure-and-launch coverage in `tests/test_e2e.py`.
