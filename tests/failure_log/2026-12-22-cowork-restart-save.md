- date: 2026-12-22
- test: `tests/native_claude/cowork_display_tests/display.test.ts::usage loads and drains saves across restart without blocking steps`
- kind: caught regression
- PR: #2476

A restart could load an older snapshot while a previous save was in flight. Restoration now waits for the previous write chain without blocking inference.
