- date: 2026-12-06
- test: `tests/test_cowork_session_evidence.py::test_native_child_without_stop_reason_requires_matching_completed_handback`
- kind: test bug
- PR: #2170

[Main CI run 47642522724](https://github.com/databricks/unity-gateway/actions/runs/47642522724/job/146059968531)
failed Windows Cowork routing with "Child has no completed non-empty assistant reply".
The GLM 5.3 Flash child returned a greeting with `stop_reason: null`, while the parent
recorded its matching native delegation receipt as `completed` and finished its own turn.

The shared Windows/macOS evaluator accepts a missing child stop reason only when
the child's final nonempty model reply matches the already-correlated completed
receipt. Parent completion, child/model identity, API errors, routing decisions,
and routing-off checks remain enforced. Regressions cover routing on/off and reject
empty/mismatched/missing handbacks, running/error receipts, wrong models, and
unfinished tool-use replies. Existing missing-completion checks remain unchanged.

Validation: the two positive regression cases fail before the fix. Native Windows
evidence is replayed locally; a fresh native Desktop execution remains a separate
CI validation. No product behavior changes.
