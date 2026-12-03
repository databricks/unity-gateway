- date: 2026-12-02
- test: `tests/test_published_agent_config.py::TestOrdinaryCodexNativeConfig::test_revert_removes_native_files`
- kind: test bug
- PR: #2003

`TestOrdinaryCodexNativeConfig.native_writes` monkeypatched `managed_files._privileged_replace`
but not `managed_files._privileged_remove`, causing `revert_managed_file` to invoke real
`/usr/bin/sudo -n rm -f` on the temp file and fail on hosts without passwordless sudo. Patched
`_privileged_remove` in the fixture.
