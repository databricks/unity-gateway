- date: 2026-12-22
- test: `tests/test_integration_contract.py::test_windows_desktop_experiment_keeps_visible_setup_before_the_restart_gate`
- kind: change detector
- PR: #2617

The contract pinned two Windows Desktop journeys. Adding the routed-subagent journey introduced a third `WindowsApp` block and initially omitted its first-interaction phase marker. The contract now checks all three setup and restart gates, and the new journey records that marker after restart.
