- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_the_test_tools_have_the_shapes_gateways_have_refused`
- kind: change detector
- PR: #2847

The test required every server tool to be named in the tool_call task. next_clue belongs to the multi_turn task, so the test checks each task names its own tools.
