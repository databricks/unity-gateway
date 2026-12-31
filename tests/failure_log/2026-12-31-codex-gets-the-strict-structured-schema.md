- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_codex_is_given_a_schema_file_that_holds_the_schema`
- kind: change detector
- PR: structured output check

Codex now gets the strict-mode schema, since OpenAI refused the optional `country` in a live run (52876283240). This test expected Codex's schema file to hold the shared schema, so it now expects `STRUCTURED_STRICT_SCHEMA`. For the same reason, the stub adds `"country": null` when its schema file requires `country`, as a strict-mode model would. The Codex cases of `test_structured_output_passes_when_the_final_answer_fits_the_schema` and `test_structured_output_fails_on_a_bad_final_answer` now expect that key. `test_claude_is_given_the_schema_inline_and_only_the_read_tool` compares the parsed schema, because `STRUCTURED_SCHEMA_TEXT` is gone. Each test still checks the same thing.
