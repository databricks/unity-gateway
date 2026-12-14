- date: 2026-12-14
- test: `tests/e2e_cuj/test_cuj7_model_discovery.py::TestUnmanagedModelDiscovery::test_ug_codex_saved_provider_smart_routing`
- kind: test bug
- PR: #2404

Both attempts of one CI job failed with no product change, for different reasons. Attempt 1: the
routed child's first inference request got a gateway 502, Codex resent it and the child finished,
but `served_inference_request` required the first request to be 200. It now accepts a Codex 5xx
when an identical request was resent and that retry was served. Attempt 2: the
root quoted the test's `Delegate this task to one subagent: ...` request into the owner's brief,
so the child tried to delegate again through `codex exec` and stopped at an approval dialog until
the 240s wait expired. The test now dictates the owner's message (the plain file task between
BEGIN and END), as the native v2 routing test does, and CUJ waits reject Codex's command-approval
dialog at once. A first attempt that sent only the plain task failed in CI: the root then read the
file itself instead of delegating. Live behavior of the dictated brief is validated only by CI.
