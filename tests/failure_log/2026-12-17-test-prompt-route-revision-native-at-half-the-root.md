- date: 2026-12-17
- test: `tests/test_codex_owner_contract.py::test_prompt_route_revision_native_at_half_the_root`
- kind: change detector
- PR: #2517

The legacy-opt-in branch drove the prompt route through the raw exported
`ENABLE_SMART_ROUTER_PROMPT_ROUTE` flag. The flag no longer controls routing,
so the branch consumes the launch mapping — `apply_config` inside
`version_scope`, then the session revision record — before pricing; the
native-verdict and honors-request assertions are unchanged.
