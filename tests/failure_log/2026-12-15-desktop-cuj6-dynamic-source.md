- date: 2026-12-15
- test: `tests/e2e_cuj/test_cuj6_repeated_config.py::test_phase_b_drops_the_static_codex_catalog`
- kind: caught regression
- PR: #2231

Switching from static gateway models to a UC model location left the Desktop catalog attached. Explicit incompatible reconfiguration now detaches only the UG-owned Desktop reference, preserving foreign catalogs and user settings. The existing strict removal and real discovery checks remain unchanged.
