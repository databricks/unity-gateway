- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::manual replacement of a placed Auto report releases failed-validation fallback`
- kind: caught regression
- PR: #2484

The strengthened existing test found auto-main still present after manual feedback opened. The command released fallback ownership without closing the old pane. Manual replacement now closes that pane while retaining its report target and the existing fallback checks.
