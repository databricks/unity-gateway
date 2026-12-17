- date: 2026-12-17
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py::TestCujSmartRouting::test_managed_smart_routing_orchestrates_claude_without_routing_the_first_prompt`, `tests/e2e_cuj/test_cuj4_smart_routing.py::TestCujSmartRouting::test_with_model_override_bypasses_router_and_uses_requested_model[claude]`, `tests/e2e_cuj/test_cuj9_model_sources.py::TestModelSources::test_sources_claude_discovers_mixed_models_and_uses_custom_default`, `tests/e2e_cuj/test_cuj9_model_sources.py::TestModelSources::test_sources_claude_inference_on_each_source_model`, `tests/e2e_cuj/test_cuj9_model_sources.py::TestModelSources::test_sources_claude_routing_response_selects_an_expanded_source`
- kind: caught regression
- PR: #2475

The CUJ runs failed because the default preset's prompt route, newly on for every user,
routed prompts it must not: the managed Claude session's first prompt and every
pinned-model headless task made a prompt-time `routes:select` the journeys assert never
happens, and a delegated headless run could not hand its answer back
(`ug_answer_delivery: rejected`). The fix is in `src/`: the prompt-route launch shapes keep
the per-prompt route off — a pinned root model (ug's `--model` or a forwarded model flag)
and a headless `--print` run register the prompt hook without routing options, and the
prompt-route price wait uses the same predicate — for Claude and Codex alike. The pinned
and print journeys are unchanged; the two no-pin interactive journeys were updated to the
new contract: the managed default's orchestrator routes the first prompt, and the turn
still completes on the default model.
