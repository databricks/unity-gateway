- date: 2026-12-18
- test: `tests/test_cuj_session.py::test_copilot_app_failures_do_not_name_the_account`
- kind: change detector
- PR: #2423

The Copilot app driver's `AppDesktop` now takes the installed release's version, so a launch can
check the app is that release or newer. The test built it without one and failed with a
`TypeError`; it now passes a version.
