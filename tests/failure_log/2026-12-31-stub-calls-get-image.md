- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_a_budget_error_on_one_model_skips_only_that_model`
- kind: change detector
- PR: #2851

This and the other tests that run the stub harness against a harness with the test server failed because the new image_tool_result check ran and the stub never called `get_image`, so the pair became PARTIAL. The stub now calls `get_image` and answers with the code it decodes from the PNG the server returns; no test changed. The others: `test_a_deferred_tool_found_through_tool_search_and_used_passes`, `test_a_harness_that_sends_headers_gets_them_masked`, `test_a_login_workspace_needs_no_public_chat_model`, `test_a_pinned_agent_reports_a_newer_release`, `test_a_working_model_passes_with_the_answering_model_unverified`, `test_an_external_run_writes_its_own_results`, `test_codex_is_launched_and_graded_through_its_own_command`, `test_multi_turn_passes_when_the_agent_walks_every_clue_to_the_token`, `test_streaming_passes_when_the_final_message_counts_to_the_end`, `test_the_blocked_prompt_check_is_off_unless_its_input_is_set`, `test_the_deferred_tool_check_runs_only_when_asked`, `test_tool_call_passes_on_valid_calls_to_the_test_tools`.
