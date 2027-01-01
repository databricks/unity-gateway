- date: 2026-12-31
- test: `tests/test_compact_codex_hook.py::test_routed_codex_hook_keeps_compact_context`
- kind: caught regression
- PR: #2829

Six long-path cases selected the short workflow and lost the rule for an explicitly requested model. The short workflow now tells the root to omit model and effort on initial spawn and to use the exact model when the user, AGENTS.md or a skill names one.
