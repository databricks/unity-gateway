- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_on_off_preserve_all_configuration_and_other_hooks`
- kind: change detector
- PR: #2416

The test compared TOML bytes after enabling and removing the recipe. The parser preserves the original settings but may leave a blank line. Compare the settings and retain the exact catalog check.
