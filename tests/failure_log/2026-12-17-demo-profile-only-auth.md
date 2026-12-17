- date: 2026-12-17
- test: `tests/test_smart_router_demo_review.py::test_normal_and_custom_cli_auth_never_call_login_backends`
- kind: caught regression
- PR: pending

The shared dispatcher refactor initially required setup-only client metadata for
a profile-only saved CLI auth configuration. A generated CLI-profile auth helper
needs only the profile. Launch now accepts that shape without inspecting an SDK
cache, and the no-login assertions are unchanged. The full auth gate passed.
