- date: 2026-12-14
- test: `tests/test_cloud.py::test_claude_resume_sends_only_the_saved_session_id`
- kind: change detector
- PR: #2400

The parametrized case `--resume claude` before the agent name was removed: that spelling never shipped, so it is now refused. The resume-command and bare-resume cases are unchanged and still pin the saved session ID with no fresh --session-id.
