- date: 2026-12-30
- test: `tests/test_agent_antigravity.py::TestGatewayListedChatCompletions::test_a_gpt_56_on_an_allow_all_service_is_refused_as_without_a_listing`
- kind: provider response / adapter defect
- PR: #2834

On Chat Completions that a provider serves natively, GPT 5.6 and later answer 400 to tools with
their default reasoning, and the gateway passes those calls through rather than sending them over
the Responses API. So `ug antigravity` trusts the gateway's listing of Chat for these models only
where the gateway translates (the service declares the model on other APIs only), and keeps
refusing them on native Chat. In the staging model-compatibility runs, 6 cells fail if they are
let through: GPT 5.6 luna, sol and terra on Amazon Bedrock Runtime and Bedrock Mantle.

Status: open until the gateway sends these tool calls over Responses in production. Then drop the
native-Chat refusal in `provider_wire`. These 17 cells, refused today and passing on a staging
gateway, should then pass:

- Amazon Bedrock Runtime: `us.openai.gpt-6-astra`, `-luna`, `-sol`; `us.openai.gpt-6.1-sol`,
  `-terra`; `us.openai.gpt-6.2-astra`, `-sol`; `us.openai.gpt-6.3-astra`.
- Bedrock Mantle: the same eight models as `openai.gpt-6*`.
- Azure OpenAI: `gpt-5.6-luna`.

The 6 failing GPT 5.6 cells above need that gateway change to pass; check them in the same run.
