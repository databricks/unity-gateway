- date: 2026-12-29
- test: `tests/integration/test_ug_copilot_app.py::test_ug_configure_copilot_app_adds_databricks_models`
- kind: pending investigation
- PR: pending

In run 52506904866 the macOS app never exposed the Continue button after sign-in
was restored. The failure tree was blank and the driver discarded the native AX client's
window and traversal diagnostics, so the cause remains unknown. The failure artifact now
includes bounded process and accessibility lifecycle metadata without window titles or labels;
it can distinguish a missing window, an unavailable AX tree, and process exit on recurrence.
