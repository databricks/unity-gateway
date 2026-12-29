- date: 2026-12-10
- test: `tests/test_subagent_audit.py::test_model_alone_does_not_identify_a_child`
- kind: caught regression
- PR: #2288

An unrelated start consumed the only routing decision when it reported the same
model, or no model. Both cases failed on a21fe4ae. Matching by the requested model
also prevented the audit from detecting wrong-model children without start IDs.

Native spawn results now bind call IDs to child IDs. The audit compares that
child's reported model, records explicit spawn failures and leaves unidentified
starts unknown. Abandoned decisions no longer participate in heuristic matching.
Component tests cover event ordering and the generated CLI hooks; they do not
establish live delivery of the new hooks.
