- date: 2026-12-29
- test: `tests/test_agent_opencode.py::TestOpencodeLaunchModel::test_a_machine_wide_allow_list_that_hides_the_model_stops_the_launch`
- kind: test bug
- PR: #2770

The new test failed on Windows (run 52591910372) with `MachineWideWrite`: it wrote the
machine-wide config at `opencode_system_config_path()`, which on Windows is under
`C:\ProgramData`. The test setup moves only the Linux and macOS paths into `tmp_path`. The test
now pins the OS to Linux before taking the path, as the Kilo tests already do.
