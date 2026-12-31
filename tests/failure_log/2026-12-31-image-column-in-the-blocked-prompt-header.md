- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_a_blocked_prompt_summary_has_its_own_column`
- kind: change detector
- PR: image tool result check

The summary header gained an "Image tool result" column after "Multi-turn", so the expected header includes it.
