- date: 2026-12-11
- test: `tests/test_macos_cowork_harness.py::test_startup_recovery_never_submits_until_current_vm_is_ready`
- kind: caught regression
- PR: #2342

A typed setup UI timeout could relaunch Desktop despite invalid current-launch VM evidence.
Require an available or missing summary before either UI or VM retry classification. Invalid
evidence stays fatal and triggers full process cleanup without another launch or functional
action. Real parser/filesystem lifecycle cases cover rotated, unreadable and oversized logs,
including checkpoint failures, in standalone and combined journeys. Truly missing/not-created
logs and readable marker-free evidence retain bounded setup recovery.
