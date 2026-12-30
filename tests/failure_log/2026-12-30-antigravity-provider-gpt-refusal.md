- date: 2026-12-30
- test: `tests/test_agent_antigravity.py::TestProviderWire::test_a_model_whose_tools_fail_on_chat_completions_is_refused_on_any_service`
- kind: change detector
- PR: #2824

The case used the bare `gpt-5.6`, which the workspace's Responses path now serves with tools, so it
was no longer refused once the workspace rule was removed. A provider service's GPT 5.6 model is
still refused, because its requests go to the provider instead of through that path, so the case now
uses a provider service's GPT model.
