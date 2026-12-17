- date: 2026-12-14
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_completes_a_gateway_turn`
- kind: test bug
- PR: #2231

The Desktop journey asked the child for a filename relative to Desktop's own managed workspace
directory, while the disposable `FileTask` lives in the integration runner's project directory.
The child correctly reported that the relative file did not exist. The prompt now supplies the
absolute file path already provided by `FileTask.prompt_with_path`.
