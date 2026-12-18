- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[smart-router-debug.test.ts]`
- kind: caught regression
- PR: #1982

Malformed target receipts could start a metadata-only investigation, and an unsupported target-inspection option showed a generic retry message. Validate the receipt and direct unsupported clients to ordinary Isaac feedback.
