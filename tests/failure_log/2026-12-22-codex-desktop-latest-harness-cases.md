- date: 2026-12-22
- test: `tests/test_integration_contract.py::test_latest_harness_runs_the_newest_signed_chatgpt_app`
- kind: change detector
- PR: #2617

The latest-harness contract's expected macOS cases omitted the new routed-subagent journey. Added it to the expected collection.
