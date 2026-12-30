- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_launch_refreshes_prices_for_savings_or_orchestration`
- kind: change detector
- PR: #2637

The launch fixture patched a removed metadata lookup. Launch behavior remains covered with the source-owned rates response.
