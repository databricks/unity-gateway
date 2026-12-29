- date: 2026-12-17
- test: `tests/test_integration_evidence.py::test_claude_routing_recovery_validates_observed_spawn_outcomes`
- kind: test bug
- PR: #2288

The evidence assertion rejected successful recovery after a pre-tool decision
was denied or interrupted without a terminal hook. It also accepted start-only
evidence. It now requires an identified result, validates every observed result
or failure for selected calls, and retains all observed model-mismatch failures.
