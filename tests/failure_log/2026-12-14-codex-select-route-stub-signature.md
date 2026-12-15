- date: 2026-12-14
- test: `tests/test_codex_smart_routing_v2.py::test_routing_request_uses_models_prompt_and_same_token`, `tests/test_codex_smart_routing_v2.py::test_routing_request_sends_each_model_id_once_as_given`
- kind: change detector
- PR: attachment-context routing payload

The two tests stubbed `routing.select_route` with a signature that named
every keyword `request_routing_decision` passes, so the attachment-context
payload's new `attachment_context` keyword raised `TypeError` inside the
stub. The product change is correct — `select_route` gained an optional
keyword that is `None` on these paths — and the stubs were pinning the
transport's exact keyword set. The fix adds `**_` to both stubs so they keep
asserting what they were written to assert (the models/prompt/token passed
through) without coupling to the full keyword list.
