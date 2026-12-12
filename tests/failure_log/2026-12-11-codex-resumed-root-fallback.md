- date: 2026-12-11
- test: `tests/test_codex_owner_contract.py::test_resumed_codex_fallback_does_not_reuse_the_previous_routed_root`
- kind: caught regression
- PR: #2331

A resumed thread retained its previous routed root when the new first turn's selection failed or had no prompt. Both cases failed through the attribution reader before the fix. Clear the previous root before first-turn routing so those paths use the launch root; successful routing still records its selected root.
