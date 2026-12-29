- date: 2026-12-29
- test: `tests/test_compact_codex_hook.py::test_compact_codex_revision_preserves_v3_capabilities`
- kind: change detector
- PR: #2787

The initial test compared a private preset registry. It now compares the resolved launch
settings for both agents, retaining the v3-equivalence check without pinning registry layout.
