- date: 2026-12-15
- test: `tests/test_codex_desktop_windows_hook.py::test_disabled_windows_hook_preserves_native_fallback`
- kind: caught regression
- PR: #2231

Run 49659138780 split the encoded-command binding into extra arguments before the disabled hook could return native fallback. The Windows command now passes an encoded binding; Windows shard 47 passed in run 49660301148.
