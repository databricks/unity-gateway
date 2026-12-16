- date: 2026-12-16
- test: `tests/test_integration_contract.py::test_codex_desktop_macos_ci_is_blocking_and_installs_a_pinned_app`
- kind: change detector
- PR: #2231

The macOS Desktop collection contract expected two journeys. A new default GPT v2 routing journey was added alongside the existing GLM v1 journey, so the contract now lists all three cases collected by the job and harness-latest workflow.
