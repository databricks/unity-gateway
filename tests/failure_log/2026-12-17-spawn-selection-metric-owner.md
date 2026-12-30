- date: 2026-12-17
- test: `tests/test_routed_effort_core.py::test_abandoned_selection_is_reported_once_by_the_boundary`
- kind: caught regression
- PR: #2468

The spawn boundary and an abandoned selection both recorded routing durations and failures. The boundary now publishes each bounded call's one observation at settlement. A selection that ends after the deadline publishes nothing, and a duration sample is recorded only when a selection ran. The regression releases a late failed HTTP attempt and requires exactly one duration and one error.
