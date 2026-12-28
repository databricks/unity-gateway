- date: 2026-12-28
- test: `tests/integration/test_ug_codex_initial_prompt.py::test_codex_initial_prompt_keeps_policy_metadata_and_feedback_off`
- kind: test bug
- PR: #2739

Two full runs on the same commit failed this test on Windows, on both the first try and the
rerun, because one request got a 429 (`REQUEST_LIMIT_EXCEEDED`, `retry-after: 60`). Codex waited,
resent the request and finished the task, but the check required a 200 for every request.
`assert_served` and `served_inference_request` now accept a 429 when the agent's own identical
resend got a non-empty 200. A request that never succeeds, or fails any other way, still fails.
