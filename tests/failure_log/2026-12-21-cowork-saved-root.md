- date: 2026-12-21
- test: `tests/test_cowork_plugin.py::test_revert_uses_saved_root_and_removes_owned_files`
- kind: test bug
- PR: #2621

The temporary Desktop profile still searched real Cowork accounts for orphaned
registrations. This added unrelated uninstall calls. Redirecting the Desktop
account root into the fixture isolates the saved account under test.
