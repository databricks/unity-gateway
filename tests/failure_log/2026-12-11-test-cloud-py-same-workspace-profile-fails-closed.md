- date: 2026-12-11
- test: `tests/test_cloud.py::test_auth_with_another_profile_on_same_workspace_is_left_alone`
- kind: change detector
- PR: #2344

The test pinned the old warn-and-continue behavior for a Sandbox whose ug is configured for the
same workspace with another profile or authentication mode. Launching it could start a remote
browser login, which `ug cloud` never starts, so `ensure_remote_auth` now fails closed with
guidance instead. Renamed to `…_fails_closed` and updated to expect the error; the no-overwrite
assertion (no `ug configure` runs) is unchanged.
