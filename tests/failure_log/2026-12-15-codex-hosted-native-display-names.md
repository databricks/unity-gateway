- date: 2026-12-15
- test: `tests/test_codex_catalog.py::test_raw_native_hosted_labels_use_shared_names_without_changing_metadata`
- kind: caught regression
- PR: #2231

Fallback entries already used readable labels, but retained native hosted entries could
keep their raw service ID as the display name. Known hosted entries now use the shared
name formatter only for missing/raw labels, preserving existing friendly labels,
metadata, and exact request IDs. Native child-header rendering still needs verification.
