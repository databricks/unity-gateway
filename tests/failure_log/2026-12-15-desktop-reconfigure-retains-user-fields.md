- date: 2026-12-15
- test: `tests/test_desktop_setup.py::test_reconfigure_refreshes_owned_fields_and_keeps_known_preferences`
- kind: change detector
- PR: #2424

The test now expects a device-level folder preference to survive reconfigure while unallowlisted
fields are removed. Workspace-bound network preferences are retained only for the same workspace
identity.
