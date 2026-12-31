- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_every_new_test_server_draws_a_fresh_four_digit_code`
- kind: change detector
- PR: #2853

The test read the code straight from the picture file. The file is now the PNG masked with a keystream from a random key per server, so the test checks it isn't a PNG, decodes it with the server's key, and checks each server gets its own key.
