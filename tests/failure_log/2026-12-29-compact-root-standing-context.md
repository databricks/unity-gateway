- date: 2026-12-29
- test: `tests/test_skills.py::test_claude_standing_context_follows_recorded_revision`
- kind: caught regression
- PR: #2783

The compact revision sent the original long description in standing context. It now sends the compact description for prompts and compaction.
