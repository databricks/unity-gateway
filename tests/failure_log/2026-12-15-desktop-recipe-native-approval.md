- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_on_and_status_offer_native_user_approval_without_changing_trust`
- kind: change detector
- PR: #2416

Enabling now adds the recipe to native configuration. Check that field explicitly and verify every original setting, including trust, remains unchanged.
