- date: 2026-12-30
- test: `tests/test_claude_launch_settings.py::test_windows_pinned_model_spills_settings_until_process_exits`
- kind: change detector
- PR: #2683

Run 52845225230 passed all 54 Windows launcher checks, but four Claude launch
cases failed on both operating systems. The fixture replaced the launcher's OS
module with a facade containing only name and environment. The valid-descriptor
query added for Windows handoff therefore raised AttributeError for missing fstat.
The WinError 206 text in the traceback was a synthetic source condition, not the
raised exception. A local run reproduced all four missing-attribute failures.

Expose the real os.fstat through the existing fixture facade. Keep its isolated
platform/environment and every oversized-command, temporary settings lifetime,
literal argument, signal, exit status and saved-file assertion unchanged. No
production fallback or new mirror test is needed.
