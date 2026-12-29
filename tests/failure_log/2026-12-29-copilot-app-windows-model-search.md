- date: 2026-12-29
- test: `tests/integration/test_ug_copilot_app.py::test_ug_configure_copilot_app_adds_databricks_models`
- kind: pending investigation
- PR: pending

Windows run 52506904866 failed after revert because the model search contained `HHaiku`
instead of `Haiku`, including after its existing Ctrl+A retry. The reason the input was
duplicated is not established. The driver now clears the search through the app's visible
control and confirms it is empty before its existing second typing attempt; it still fails if
clearing or typing fails. This avoids relying on an unverified selection during recovery.
