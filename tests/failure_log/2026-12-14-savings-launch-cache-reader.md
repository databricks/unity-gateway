- date: 2026-12-14
- test: `tests/native_claude/test_savings_launch.py::test_savings_launch_completes_a_turn_before_rates_arrive`
- kind: change detector
- PR: #2247

The native launch test pinned price-cache version 2 after the numeric-namespace fix
intentionally invalidated that format. Verify the expected rates through the
pricing reader instead. Keep the checks for a completed turn before rates arrive,
refresh timestamps, later usage, workspace isolation and cleanup.
