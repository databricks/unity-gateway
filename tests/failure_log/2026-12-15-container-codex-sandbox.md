- date: 2026-12-15
- test: `tests/integration/test_ug_codex_headless.py::test_ug_codex_headless_prompt_argument`
- kind: pending investigation
- PR: #2416

Codex 0.177.4 reached inference in an isolated Linux container, but its file task failed because bubblewrap could not create a user namespace. Native Desktop routing and usage attribution remain unverified in this environment.

Read-only `system.ai_gateway.usage` lookup for workspace 1965859176160743 and the two test thread IDs `01a27a50-09cf-7380-bc0e-fd91f7547317`, `01a27a50-339d-7072-a876-54b766e82ab1` found six successful `system.ai.gpt-6-luna` inference rows, all with null `session_metadata.smart_router_name`. These are CLI calls, not Desktop toggle evidence.
