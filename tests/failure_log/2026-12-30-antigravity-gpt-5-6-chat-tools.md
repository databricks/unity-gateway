- date: 2026-12-30
- test: `tests/test_agent_antigravity.py::TestChatCompletionsModels::test_explains_models_antigravity_cannot_use`
- kind: change detector
- PR: #PENDING

The rule that refused GPT 5.6 and later on Chat Completions is removed, so the expectations that pinned
that refusal now list those models as offered. The launch tests that list the offered models include
them too. The refusal case that remains for a GPT 5.6 model is one the workspace serves only through
Responses.
