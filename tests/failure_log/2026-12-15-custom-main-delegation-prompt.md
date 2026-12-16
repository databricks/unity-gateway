- date: 2026-12-15
- test: `tests/e2e_cuj/test_cuj7_model_discovery.py::TestUnmanagedModelDiscovery::test_ug_codex_custom_main_smart_router_usage`
- kind: test bug
- PR: #2438

The custom-main usage CUJ sent `FileTask.delegate_prompt` as the parent's request. The
orchestrator included that delegation instruction in the child brief, and Codex attempted
unsupported nested delegation instead of reading the file. The CUJ now sends the parent's
delegation instruction with only the plain file task delimited for the child. Its existing
parent/child completion, routed inference, model correlation, and priced usage assertions remain.
