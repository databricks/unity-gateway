- date: 2026-12-23
- test: `tests/test_macos_cowork_harness.py::test_failed_routing_task_retains_original_error_when_activity_capture_fails`
- kind: change detector
- PR: not yet opened

Routing-on evidence now requires the parent transcript to carry the active Smart Router
Orchestrator context on a `UserPromptSubmit` hook record. The test's routing-on transcript had
none, so the new check failed first and its expected "No completed native delegation receipt"
error no longer matched. The transcript now includes the hook record, so the test still checks
that the original evidence error survives a failed activity capture.
