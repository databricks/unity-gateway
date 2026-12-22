- date: 2026-12-22
- test: `tests/test_macos_cowork_harness.py::test_toggle_logs_validate_readable_model_labels`
- kind: test bug
- PR: #2476

The test's fake Desktop used a different evidence directory from its real save helper. The fixture now keeps the helper's destination aligned with the active phase.
