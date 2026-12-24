- date: 2026-12-24
- test: `tests/test_integration_contract.py::test_vscode_lane_pins_vscode_and_copilot_and_blocks_the_gate`
- kind: change detector
- PR: see this commit's associated pull request

The test pinned the Windows advisory job to a literal GitHub-hosted runner label.
The migration intentionally selects a managed Windows runner for main-branch
schedules and manual dispatches. The version/coverage test now checks the managed
label, while parameterized routing checks evaluate the workflow expression for
main, feature, pull-request, merge-queue, and comment events and preserve hosted
fallbacks outside the eligible main runs.
