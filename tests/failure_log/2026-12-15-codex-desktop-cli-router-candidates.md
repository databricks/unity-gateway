- date: 2026-12-15
- test: `tests/e2e_cuj/test_cuj7_model_discovery.py::TestUnmanagedModelDiscovery::test_ug_codex_custom_main_smart_router_usage`
- kind: caught regression
- PR: #2231

Run 49662684549 selected bundled alias `gpt-6.1-sol` as the router model instead of a workspace model service; run 49660301148 showed the same result on its first attempt. CLI routing read candidates from the Desktop picker, which includes bundled models. When that dedicated catalog is active, offer only configured workspace services represented in it, respecting static lists. The separate Desktop picker remains unchanged. A different attempt requested an outside-sandbox command approval; its cause remains unverified and this change does not bypass it. Run 49664723921 passed the journey after its built-in retry; its first attempt failed on usage-report formatting, a separate unresolved flake.
