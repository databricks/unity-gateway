- date: 2026-12-11
- test: `tests/test_integration_evidence.py::test_claude_routing_recovery_requires_an_outcome_for_every_decision`
- kind: test bug
- PR: #2288

The integration evidence helper treated an explicit failed spawn as a successful
child lacking an ID, rejecting a later identified recovery. The offline regression
reproduced both failures (with known and unknown child models); the eight control
cases passed before the helper fix. No product code changed.

Account for explicit failures separately while requiring an identified child and
an outcome for every selected decision. Missing outcomes, unmatched failures,
unidentified successful results and all reported model mismatches still fail.
The regression setup also reuses the .ucode directory created by the root fixture
instead of failing with FileExistsError before reaching the helper.
