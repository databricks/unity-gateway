- date: 2026-12-15
- test: `tests/test_smart_router_feedback.py::test_native_model_supplied_reason_cannot_bypass_prompt`
- kind: caught regression
- PR: #2289

An invalid native off call suggested `isaac feedback` even when Isaac feedback was
disabled. The hint now follows the launch's feedback flag; rejection still leaves
routing and collection unchanged.
