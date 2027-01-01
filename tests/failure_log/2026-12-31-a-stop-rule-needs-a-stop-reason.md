- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_stop_reason_is_the_last_one_reported_or_none`
- kind: change detector
- PR: #2850

Review found that `normal_stop` passed a turn with no stop reason, even for a harness whose `stop` rule says where the reason is. So an OpenCode or Kilo run that printed 1 to 300 but lost its `step_finish` event passed. Now only a harness without a stop rule passes without a reason. This test asserted `normal_stop("", spec)` for a spec with a rule, so it now asserts the opposite, and that a spec with no rule still passes. The `nostop` case of `test_streaming_fails_on_a_cut_off_answer_or_an_abnormal_stop` is the new regression test: the full answer, no stop reason.
