- date: 2026-12-21
- test: `tests/test_native_claude_smart_router.py::test_skill_controls_one_direct_session_without_a_launcher`
- kind: test bug
- PR: #2610

An editable environment retained a packaged copy of the previous skill. The component test
now reads the skill from the checkout so it exercises the same revision as the Python code.
