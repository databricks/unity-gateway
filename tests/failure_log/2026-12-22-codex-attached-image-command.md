- date: 2026-12-22
- test: `tests/test_codex_config.py::TestIsCodexInteractiveLaunch::test_distinguishes_options_from_positionals`, `tests/test_cloud.py::test_codex_command_locates_first_native_command`
- kind: caught regression
- PR: #2648

An attached image option consumed the following command in the TUI and cloud
classifiers. Codex consumes multiple image paths only after a split flag.
