- date: 2026-12-10
- test: `tests/test_skills.py::test_orchestrator_resume_delivers_full_context_before_the_first_rewound_prompt`
- kind: caught regression
- PR: #2201

Before the first prompt after `--resume-session-at`, the transcript may still end at the
abandoned branch. Transcript-only deduplication therefore sends a reminder even though
the rewound conversation lacks the workflow. Claude now also runs the orchestrator on
`SessionStart` with source `resume`, delivering the full context before that prompt.
The regression starts with the unchanged abandoned tip and checks the registered hook,
the complete resume output and deduplication after the fresh delivery is recorded.
Codex retains its compact-only handler.
