- date: 2026-12-10
- test: `tests/test_skills.py::test_orchestrator_resume_delivers_full_context_before_the_first_rewound_prompt`
- kind: caught regression
- PR: #2201

Claude Code 2.1.325 discards SessionStart additional context on `--resume-session-at`.
Before the first new prompt is recorded, deduplication still sees the abandoned branch
and sends only a reminder. Resume now records an epoch beside the launch's controls and
emits no SessionStart context. The epoch stays in subsequent context hashes, so the first
prompt carries the complete workflow, blocked prompts replay it, and acknowledged later
prompts use reminders. Compaction preserves the epoch; another resume replaces it.
The cap regression measures the actual first-prompt delivery after resume.
