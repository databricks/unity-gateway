- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_the_test_server_lists_and_answers_get_image`, `tests/test_model_tests_runner.py::test_every_new_test_server_draws_a_fresh_four_digit_code` and the stub harness the `image_tool_result` tests launch
- kind: change detector
- PR: #2851

The test server took the code as `--code`, and its arguments are written into the agent's own MCP config, so an agent could read the answer without the picture. The runner now draws the PNG and passes the server only `--image <path>`. These tests passed `--code` or read it from the server's argv, so they now pass `--image`, check that the argv holds no code, and have the stub decode the digits from the PNG it gets. Each still requires the same PASS or FAIL as before. `test_code_read_takes_the_code_or_one_digit_off` is renamed `test_code_read_takes_one_code_exact_or_one_digit_off`, since a reply must now give exactly one 4-digit number.
