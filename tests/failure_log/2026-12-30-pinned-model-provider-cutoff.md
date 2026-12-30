- date: 2026-12-30
- test: `tests/test_cli.py::TestSubcommandRouting::test_pinned_model_routing_switch_keeps_a_pinned_claude_launch_routed`
- kind: caught regression
- PR: #2788

With `ENABLE_SMART_ROUTING_PINNED_MODEL` on, `ug claude --provider P --model m` under a first-prompt preset passed the `cli.py` routing gate as pinned, but `launch_claude` saw the provider model as the start model, so the first-prompt hold would replace it. The gate now keeps the cutoff for provider launches.
