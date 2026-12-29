- date: 2026-12-29
- test: `tests/native_claude/test_mod.py::test_root_menu_and_routed_spawn_at_native_messages_boundary`
- kind: test bug
- PR: #2784

The foreground fixture did not enable the SDK summary path, so the marker never fired. It now enables that path and checks recorded requests instead of depending on debug wording.
