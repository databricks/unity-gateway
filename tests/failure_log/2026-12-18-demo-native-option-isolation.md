- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_native_options_are_launch_local`
- kind: change detector
- PR: #2555

The exact native option comparison omitted the new interactiveDemo default.
Exercise an explicit demo launch alongside an ordinary session and verify
that Claude supplies the empty default only to the latter.
