- date: 2026-12-29
- test: `tests/test_agent_gemini.py::test_nested_gemini_child_gets_only_user_owned_summary_environment`
- kind: caught regression
- PR: #2784

A nested Gemini child copied UG's Claude-only summary flag and marker. The launch boundary now removes marked values before Gemini builds its child environment.
