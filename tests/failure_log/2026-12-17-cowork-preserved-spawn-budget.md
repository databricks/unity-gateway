- date: 2026-12-17
- test: `tests/test_cowork_routing.py::test_cowork_spawn_budget_is_ten_seconds`
- kind: caught regression
- PR: #2468

Cowork kept a thirty-second spawn budget, so an authentication that took eleven seconds still produced an accepted route. Cowork now shares the ten-second spawn budget with Claude Code and Codex. Controlled-clock cases route with nine seconds consumed and report a timeout without selecting once eleven have passed.
