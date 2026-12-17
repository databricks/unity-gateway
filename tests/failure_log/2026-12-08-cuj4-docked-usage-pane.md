- date: 2026-12-08
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py::TestCujSmartRouting::test_smart_router_preset_routes_first_prompt_then_explicit_native_subagent[subagent_auto_savings_v0-claude]`
- kind: test bug
- PR: #2206

Claude 2.1.290 placed the usage pane beside the conversation and kept its prompt
visible. The report contained the expected costs, routed model and zero savings,
but the assertion rejected every screen containing a prompt. Read the docked
pane independently, retaining numeric and model checks and rejection of quoted
full-width reports at a prompt. The regression also ensures a model name in the
conversation cannot compensate for the wrong model in the pane.

Observed in [CI job 147160087807](https://github.com/databricks/unity-gateway/actions/runs/47971813953/job/147160087807).
