- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[auto-validation.test.ts]`
- kind: caught regression
- PR: #2484

A failed empty feedback retry changed the form mode, so a later Auto retry discarded the original target. Keep the report mode with its pinned target. The chained case covers an unplaced Auto form, a thrown empty category-picker retry, and a retry of the original model choice. Separate direct retry cases cover both placement failures and both category entries; they do not establish every chained combination.
