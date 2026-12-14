- date: 2026-12-14
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_completes_a_gateway_turn`
- kind: test bug
- PR: #2231

The new routing phase reused the journey's profile-less managed configure. Desktop routing
requires an explicit saved profile, so `on` failed before hook approval. The journey now creates
the same explicit Databricks token profile used by the adjacent Desktop skill journey and passes
that profile to configure.
