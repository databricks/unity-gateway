- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_a_blocked_prompt_summary_has_its_own_column`
- kind: change detector
- PR: streaming check

The summary header gained a Streaming column after Multi-turn. The check is new, so the expected table changed with it.
