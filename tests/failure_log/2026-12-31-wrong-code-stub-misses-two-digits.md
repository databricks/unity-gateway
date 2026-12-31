- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_image_tool_result_fails_without_a_call_or_the_drawn_code` (the `wrongcode` case)
- kind: change detector
- PR: #2851

The check now passes a reply one digit off the drawn code. The stub's `wrongcode` reply was `0000`, which is one digit off any code like `3000`, so the test would have passed a wrong code now and then. The stub now changes two digits of the drawn code, and the expected error matches any 4-digit reply instead of `0000`. The test still requires a FAIL.
