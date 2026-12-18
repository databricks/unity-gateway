- date: 2026-12-17
- test: `tests/native_claude/mod_tests/smart-router-debug.test.ts`
- kind: test bug
- PR: #1982

The resume cases treated the new orchestrator epoch cleanup as a routing-control mutation. Exclude that lifecycle marker while retaining assertions against every other environment write. The added prompt-selection case also returned an invalid append-hook reply; use the runner's existing no-transcript-sink handling. Completion waits now use acknowledged Isaac result revisions instead of the debug module's private checkpoint fields.
