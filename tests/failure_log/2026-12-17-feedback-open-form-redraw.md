- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[feedback-target.test.ts]`
- kind: caught regression
- PR: #2484

A new prompt left an open feedback form showing its previous frame until another input. Invalidate the form after updating the current prompt. The native component regression keeps the form mounted and checks its earlier-task preview before any further input; its fixture lets render invalidations reach the native renderer. It fails on the preceding product and passes after the fix.
