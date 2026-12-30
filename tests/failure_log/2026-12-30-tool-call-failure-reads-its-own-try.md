- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_tool_call_fails_without_a_valid_call_to_each_test_tool`
- kind: change detector
- PR: #2847

The test read the row's error excerpt, which holds the latest failing check's error. An agent that makes no tool calls now fails the later multi_turn check too, so the test reads the tool_call try's own error.
