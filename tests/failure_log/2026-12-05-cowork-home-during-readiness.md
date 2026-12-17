- date: 2026-12-05
- test: `tests/test_macos_cowork_harness.py::test_followup_does_not_type_when_desktop_returns_home_during_composer_readiness`
- kind: change detector
- PR: #2153

The fixture assumed two navigation snapshots before Desktop returned to Home. Reusing
the already-open task snapshot removed the second read, so the fixture now injects the
page transition after the first snapshot. The regression still requires failure before
any input is delivered when composer readiness observes the wrong task page.
