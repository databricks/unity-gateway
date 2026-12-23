- date: 2026-12-10
- test: `tests/test_claude_routing.py::test_unidentified_model_mismatch_does_not_consume_sole_decision`
- kind: caught regression
- PR: #2288

An unrelated start without a tool-call ID consumed the sole pending routing
decision despite reporting a different model. The regression failed on that
incorrect association. Unidentified starts now remain unmatched, leaving the
decision available for the routed child's identified start or spawn result.
Exact-ID observations still record genuine model mismatches.
