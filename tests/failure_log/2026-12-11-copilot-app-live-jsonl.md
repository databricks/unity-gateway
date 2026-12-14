- date: 2026-12-11
- test: `tests/copilot_app_extension.test.mjs::a later sync that works replaces a pending record another start left`
- kind: test bug
- PR: #2328

The test parsed the debug log while its child was appending to it, so an empty or incomplete final record could raise `Unexpected end of JSON input`. CI did not retain the log snapshot, so the exact bytes are unknown. Live log readers now parse only newline-terminated records; malformed completed records still fail.
