- date: 2026-12-06
- test: `tests/test_e2e.py::TestGeminiAuthRecovery::test_recovers_when_initial_token_empty`
- kind: pending investigation
- PR: #2166

Run 47617484518, attempt 1, job 145980893870 timed out twice at 30 seconds on
system.ai.gemini-4-argon after token recovery succeeded. The case tags were
65b6d6723ddade0f09007dab and d0ccb6023c3f16fb69d8dfa9. The failure table shows
the same timeout on main and other branches since December 3. The upstream usage
query was denied USE SCHEMA system.ai_gateway, so the server-side cause is unknown.

Diagnostics-only: both Linux and Windows Gemini lanes now retain
`gemini-smoke-diagnostics-<OS>` artifacts for three days, even on failure.
Request-start, response-header, body-completion and error events carry the existing
case tag and CI run/attempt/commit. A missing response-header event distinguishes
waiting for headers from waiting for the body; start alone does not prove dispatch.
Only UUID-shaped x-request-id values are retained, with absent IDs explicitly null.
No prompts, credentials, URLs, arbitrary headers or body content are recorded.
Timeouts, retries, model selection and assertions are unchanged. Auth recovery is
the only caller of this direct HTTP helper; CLI launch tests use a separate path.
