- date: 2026-12-15
- test: `tests/test_cli.py::TestDeniedMachineWorkspaceSwitch::test_mdm_published_fetch_gets_installer_ref_guidance`
- kind: change detector
- PR: #2420

Global configure now passes `require_existing=False` to `sign_in`; the test stub accepted positional arguments only and failed with `TypeError`. Updated the stub to accept keyword arguments. The test still checks installer guidance.
