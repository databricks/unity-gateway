- date: 2026-12-15
- test: `tests/test_codex_catalog.py::test_retained_bundled_hosted_model_has_readable_label`
- kind: caught regression
- PR: #2231

Retained native Kimi labels regressed against main's family capability registry. Normalize raw labels through the shared formatter without requiring an exact capability key or replacing supplied friendly labels.
