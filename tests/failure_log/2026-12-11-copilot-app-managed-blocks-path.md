- date: 2026-12-11
- test: `tests/test_copilot_app_setup.py::TestManagedBlocks::test_names_the_keys_that_can_stop_the_plugin`
- kind: change detector
- PR: #2343

The test pointed the managed-settings lookup at a temp file by patching setup.py's private
`_COPILOT_MANAGED_SETTINGS` dict. The path moved to `managed_files.copilot_managed_settings_path()`,
which ug's own managed-settings writer now shares and which covers Windows too, so the dict was
gone. The test now replaces that function instead; the behavior it checks is unchanged.
