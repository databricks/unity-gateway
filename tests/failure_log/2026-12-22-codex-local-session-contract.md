- date: 2026-12-22
- test: `tests/test_codex_smart_routing_v2.py::test_directory_and_resume_flags_keep_the_full_interposer`, `tests/test_codex_metadata.py::test_native_launch_preserves_controls_policy_input_and_turn_metadata`
- kind: caught regression
- PR: #2648

The native TUI shortcut skipped root attribution, policy input capture and the native
Smart Router control. Directory and permission options now reach the owned app-server
through supported configuration and thread requests. Native-only worktree preparation
retains its original launch with a warning that routing is unavailable.
