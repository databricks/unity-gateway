- date: 2026-12-17
- test: `tests/test_codex_savings.py::test_launch_refreshes_prices_for_savings_or_orchestration`
- kind: change detector
- PR: #2477

The savings launch cases expected external app-servers to omit their collector
configuration. Attachments now need that configuration. Check that enabled
app-servers publish it with the persistent workspace price cache; retain the
disabled-mode, cached-price and cleanup assertions.
