- date: 2026-12-14
- test: `tests/test_codex_smart_routing_v2.py::test_routing_request_uses_models_prompt_and_same_token`, `tests/test_codex_smart_routing_v2.py::test_routing_request_sends_each_model_id_once_as_given`, the interposer `route_decision` stubs in `tests/test_codex_smart_routing_v2.py`, `tests/test_smart_routing_effort.py` and `tests/test_codex_owner_contract.py`
- kind: change detector
- PR: #2418

The `select_route` stubs named every keyword `request_routing_decision` passes, so the new
optional `attachment_context` keyword raised `TypeError` inside them; they now accept `**_`.
The interposer's first-turn route callback now also receives the turn's thread id, and the
stubs that stood in for it took only the prompt; they now accept an optional session id. In
both cases the product change was correct and the stubs pinned the callee's exact signature;
they keep asserting the models, prompt, token and decision they were written to check.
