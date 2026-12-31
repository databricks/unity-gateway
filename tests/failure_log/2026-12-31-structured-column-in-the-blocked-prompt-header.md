- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_a_blocked_prompt_summary_has_its_own_column`
- kind: change detector
- PR: structured output check

The summary header gained a "Structured output" column after "Image tool result", so the expected header includes it.
