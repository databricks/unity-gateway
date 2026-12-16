- date: 2026-12-10
- test: `tests/test_codex_savings.py::test_child_usage_before_spawn_receipt_keeps_its_original_baseline`
- kind: caught regression
- PR: #2247

Codex can deliver a child's completed usage before the parent's spawn notification.
The accountant discarded those events and permanently hid the estimate. Retain bounded
accounting events until parentage is known, then replay them with their original controls,
baseline and time. Nested child metadata must also wait for its parent so native model
mismatches still suppress the estimate. Regression cases failed before these fixes;
negative controls cover missing starts, disabled and unrouted work, session isolation,
and buffer overflow. Native CI remains required to validate the original event sequence.
