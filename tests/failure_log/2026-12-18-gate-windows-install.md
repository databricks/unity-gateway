- date: 2026-12-18
- test: `tests/test_claude_header_mod.py::test_windows_installs_and_removes_the_mod_beside_the_managed_file`
- kind: caught regression
- PR: #2470

The stacked recipe install failed on Windows because the gate module was not an allowed managed target; that branch now adds its exact path.
