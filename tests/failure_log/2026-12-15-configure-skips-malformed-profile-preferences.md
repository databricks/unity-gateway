- date: 2026-12-15
- test: `tests/test_claude_desktop.py::test_configure_skips_malformed_profile_preferences`
- kind: caught regression
- PR: #2424

Malformed Desktop preference values were carried into the regenerated profile. Configure now
validates the supported preference shapes, warns, and omits an invalid field while applying
current workspace settings.
