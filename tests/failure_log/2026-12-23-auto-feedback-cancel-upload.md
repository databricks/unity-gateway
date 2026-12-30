- date: 2026-12-23
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::Cancel during feedback preparation abandons the Auto-off request and its upload`
- kind: caught regression
- PR: #2484

On `af60af15`, Cancel on a turn-off form whose submission was still preparing
skipped the supersede step, so the report still uploaded Task A. The case failed
on the upload assertion. Cancel and Escape now end the preparation through one
helper for both forms, so nothing uploads and routing is unchanged.
