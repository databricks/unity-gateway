- date: 2026-12-14
- test: `tests/test_cloud.py::test_modern_sandbox_starts_with_quiet_startup_and_absolute_ug`
- kind: change detector
- PR: #2400

The test asserted that no `python3` appears in the interactive Claude command, to rule out the legacy python3 probe. Interactive Claude now runs a python3 trust prelude before the launch, which is the intended behavior. The assertion now checks for the modern launch line itself.
