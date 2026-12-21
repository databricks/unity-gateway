- date: 2026-12-21
- test: `tests/test_cowork_routing.py::test_spawn_validation_timeout_is_not_retried`
- kind: test bug
- PR: #2609

Equal spawn and validation deadlines sometimes coincide on the Windows clock. Use a strictly shorter spawn budget to exercise a truncated validation.
