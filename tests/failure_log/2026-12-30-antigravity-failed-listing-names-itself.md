- date: 2026-12-30
- test: `tests/test_agent_antigravity.py::TestGatewayListedChatCompletions::test_a_gpt_56_the_gateway_lists_only_on_responses_is_refused_as_without_a_listing`
- kind: change detector
- PR: #2834

The test required a GPT 5.6 refusal to read the same whether the gateway listed the model on Responses only or
its listing failed. A service that is unusable because its listing failed now says so and suggests a retry, so the
two refusals differ by that suffix. The test asserts the suffix on the failed case.
