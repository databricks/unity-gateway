- date: 2026-12-10
- test: `tests/e2e_cuj/test_cuj7_model_discovery.py::TestUnmanagedModelDiscovery::test_ug_codex_custom_main_smart_router_usage`
- kind: test bug
- PR: #2247

Run `48628680799`, job `149447670411`, completed the custom-main parent and
routed child tasks but stopped before the usage command. The gateway selected
`system.ai.gpt-6-1-sol`; Codex correctly requested its native alias `gpt-6.1-sol`.
The test incorrectly required the native alias to start with `system.ai.`.

Check the raw gateway selection and routing receipt exactly, then compare the
native alias by documented model identity. Check the report's normalized model
name as well. Save pricing and usage before routing assertions and again after
the usage command so either failure retains accounting evidence. This repair
does not establish that the earlier unavailable-estimate failure is fixed.
