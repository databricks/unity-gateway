- date: 2026-12-18
- test: `tests/test_codex_savings.py::test_orchestrated_app_server_does_not_wait_for_trickling_prices`
- kind: test bug
- PR: #2574

Windows CI failed in [merge-queue run 50396310496](https://github.com/databricks/unity-gateway/actions/runs/50396310496)
(57/64) and [workflow_dispatch run 50403434313](https://github.com/databricks/unity-gateway/actions/runs/50403434313)
(job 155511676071, 63/64, `[system.ai.gpt-6-luna]`, still failing after a rerun). Both failed at
`assert started.wait(1)`, then at the cleanup `assert finished.wait(2)`.

The price refresh's query POST and its 404 fallback GET share one time budget, and the test set
that budget to 0.2 s. A slow POST used the budget up, so the GET was never sent and the server
never saw the request. The test now uses a 10 s budget and checks ordering: the launch returns
while the server still holds the response open, and only then is the response released. Product
behavior is unchanged.
