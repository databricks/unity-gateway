- date: 2026-12-30
- test: `tests/test_cowork_routing.py::test_spawn_validation_timeout_is_not_retried`
- kind: test bug
- PR: #2609

The spawn's shortened route budget (0.2 s) was not reliably below the stalled validation's
deadline on the coarse Windows clock (2a02710c), so the spawn sometimes finished inside the budget and the
timeout assertion failed with no product change. The budget is now 0.1 s, strictly below the
deadline. This is the fourth budget change for this test; a deterministic clock would remove
the timing dependence and is left for a follow-up.
