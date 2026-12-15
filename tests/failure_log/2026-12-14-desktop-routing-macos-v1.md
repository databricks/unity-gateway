- date: 2026-12-14
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_completes_a_gateway_turn`
- kind: test bug
- PR: #2231

The first automated routing attempt used the shared managed GPT-5.6 Sol fixture. That model starts
Desktop turns on native multi-agent v2, which Desktop routing intentionally preserves unchanged.
The journey now uses a checked-in GLM 5.3 Flash parent fixture with a second routable model, matching
the v1 prerequisite documented for this feature.

Historical: v2 dispatch is also supported now; this fixture alone does not validate live v2 routing.
