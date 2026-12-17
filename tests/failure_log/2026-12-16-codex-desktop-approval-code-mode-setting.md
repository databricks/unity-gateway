- date: 2026-12-16
- test: `tests/test_codex_hook_approval.py::test_noninteractive_on_approves_only_native_identity`
- kind: change detector
- PR: #2231

The approval test expected an identical config during opt-in. It now checks that the native code-mode setting is the only change while routing is on and that off restores the original bytes. The exact hook identity, trust hash and native approval call assertions still run.
