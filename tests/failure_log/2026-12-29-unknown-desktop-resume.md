- date: 2026-12-29
- test: `tests/test_codex_adapter_diagnostics.py::test_preflight_bridge_records_fixed_reason_without_forwarding_or_mutation`
- kind: change detector
- PR: #2683

Unknown `thread/resume` requests now pass through as caller-owned chats after Desktop relaunch, so they no longer emit the old `unknown_resume` refusal. The rejection matrix retains the unsupported unknown-fork case; separate control tests assert resume pass-through and no UG mutation.
