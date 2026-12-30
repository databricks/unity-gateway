- date: 2026-12-29
- test: `tests/test_e2e.py::TestPiLaunch::test_launch_pi_per_model[gemini-system.ai.gemini-4-argon]`
- kind: pending investigation
- PR: #2773

[Main CI run 52538678415](https://github.com/databricks/unity-gateway/actions/runs/52538678415/job/162550784998) timed out twice on Windows after 120 seconds. The retained Pi lifecycle artifact reports that the launcher was still alive at each timeout, then exited with code 1 after the test killed it; it does not establish whether a model request was sent or received a response. Later main runs passed but do not establish the cause.

The Pi test harness now retains bounded Node HTTP lifecycle metadata in the existing `pi-launch-diagnostics-windows-latest` and `pi-launch-diagnostics-ubuntu-latest` artifacts, correlated by case ID and process-local request ID. `request_body_sent` is not proof that the service received the request; the observer covers Node undici traffic only, and missing asynchronous events are inconclusive. The cause remains unresolved; this is diagnostics only.
