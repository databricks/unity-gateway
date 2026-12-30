- date: 2026-12-30
- test: `tests/test_agent_antigravity.py::TestChatCompletionsModels::test_explains_models_antigravity_cannot_use`,
  `tests/test_agent_antigravity.py::TestProviderWire::test_a_model_whose_tools_fail_on_chat_completions_is_refused_on_any_service`
- kind: change detector
- PR: #2824

The rule that refused GPT 5.6 and later on Chat Completions is removed, so the expectations that pinned
that refusal now list those models as offered. The launch tests that list the offered models include
them too. The refusal case that remains for a GPT 5.6 model is one the workspace serves only through
Responses. A provider service's GPT 5.6 model is still refused, because its requests don't go through
the gateway's Responses path, so the provider refusal case now uses a provider service's GPT model.
