- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_get_image_draws_the_code_as_a_black_on_white_png`
- kind: change detector
- PR: #2854

The test server now draws the code as smooth strokes instead of a 5x7 pixel font, because GPT models misread the pixel font. This test's `read_code` helper read the digits back cell by cell from the pixel font, so it broke, along with `test_the_test_server_lists_and_answers_get_image` and `test_every_new_test_server_draws_a_fresh_four_digit_code`, which use the same helper. `read_code` now matches each digit's place against the server's own glyph for each digit and checks the rest is white; the tests didn't change.
