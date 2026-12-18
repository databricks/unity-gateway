- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::manual replacement of a placed Auto report releases failed-validation fallback`
- kind: test bug
- PR: #2484

The first version called $.ui.close on the native test facade, which does not expose that method. The test now uses the existing registered-handler fixture to deliver the host close event and the validation result. No production change was made to accommodate the test API. The corrected case fails on the unchanged product because the fallback model remains Auto.

Observed on Claude Code 2.1.325 with published source `5c3c47cb16ab528f542a308706829b6db27d1990`. These component checks use controlled engine boundaries and make no model or feedback-upload requests.
