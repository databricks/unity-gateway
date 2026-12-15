- date: 2026-12-12
- test: `tests/test_desktop_mdm_windows.py::test_runtime_discards_provisioning_auth_but_keeps_current_user_home`
- kind: test bug
- PR: #0000

The test runs the Windows runtime script in-process, and that script removes the inherited
`VIRTUAL_ENV`. The test never registered `VIRTUAL_ENV` with monkeypatch, so fixture isolation
reported the deletion as a leak at function and session teardown. The test now sets it through
monkeypatch, so the variable is restored after the test.
