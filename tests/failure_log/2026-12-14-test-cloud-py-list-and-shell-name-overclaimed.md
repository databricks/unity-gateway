- date: 2026-12-14
- test: `tests/test_cloud.py::test_list_stays_on_the_profile`
- kind: test bug
- PR: #2400

Renamed from test_list_and_shell_stay_on_the_profile: the test only runs `list`, never `shell`, so the name overclaimed. No product change and no failure.
