- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_image_tool_result_fails_without_a_call_or_the_drawn_code`
- kind: change detector
- PR: #2853

The `twostarts` case pinned a FAIL for a harness that starts the server twice. Such a harness now passes when both starts come before any call, as Antigravity's do, so the case moved to its own passing test. The no-call cases read the picture straight from disk; the file is now masked, so the stub decodes it with the key from its config, which still fails for making no call.
