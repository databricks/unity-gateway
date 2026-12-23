- date: 2026-12-23
- test: `tests/test_claude_windows_smart_routing.py::test_windows_subagent_routing_uses_native_binary_without_unix_imports`
- kind: change detector
- PR: #2672

The test simulates Windows only by patching `os.name`. The new persistent Claude launch
directory takes an owner lock through `file_lock_cross_os` and builds `Path` objects, so the
test's `fcntl` import guard and the `WindowsPath` it produced on Linux failed. The test now
patches `Path` in `claude_launch_directory` and `orchestrator` and allows the guarded wrapper
import; the asserted behavior (launch directory removed after exit) is unchanged.
