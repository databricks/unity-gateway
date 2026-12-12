- date: 2026-12-12
- test: `tests/test_codex_owner_contract.py::test_resumed_codex_clears_stale_root_while_orchestration_is_off`
- kind: caught regression
- PR: #2331

A resumed Codex thread kept its previous routed root when its first turn started with orchestration off. Re-enabling orchestration then read the stale root. The first turn now clears the old record independently of the current setting.
