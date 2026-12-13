- date: 2026-12-11
- test: `tests/test_macos_cowork_harness.py::test_startup_recovery_never_submits_until_current_vm_is_ready`
- kind: caught regression
- PR: #2342

The startup deadline clipped the separate warm-up completion allowance. Give a ready VM up to 240 seconds to finish warm-up, bounded by startup deadline plus 240; reset the startup deadline for any permitted new launch. Late readiness, warm-up exhaustion and recovery cases verify completion, boundedness and no functional task replay.
