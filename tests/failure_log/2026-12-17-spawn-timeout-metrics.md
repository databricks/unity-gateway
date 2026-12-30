- date: 2026-12-17
- test: `tests/test_routed_effort_core.py::test_spawn_deadline_miss_records_fallback_metric`
- kind: caught regression
- PR: #2468

Spawn timeouts used the duration metric name as the error operation and emitted no duration sample. Record the elapsed selection wait and use `routing_decision`, matching other routing failures. The regression checks recorder observations, including the subagent trigger and fallback label.
