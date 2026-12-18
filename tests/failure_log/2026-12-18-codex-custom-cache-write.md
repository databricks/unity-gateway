- date: 2026-12-18
- test: `tests/test_codex_savings.py::test_custom_service_native_cache_writes_require_all_targets_verified`
- kind: caught regression
- PR: #0

A custom service with directly priced cache writes and distinct hosted GPT primary and
fallback models made the Codex usage report unavailable. The refresh now retains separately
verified native cache-write semantics when every destination supports them. PR number pending.
