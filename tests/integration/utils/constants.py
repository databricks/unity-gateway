"""Shared constants for the integration CUJs."""

CLAUDE_TEST_MODEL = "system.ai.claude-haiku-4-5"
# How Copilot CLI's picker and footer name CLAUDE_TEST_MODEL.
CLAUDE_TEST_MODEL_LABEL = "Claude Haiku 4.5"
CLAUDE_RELAY_TEST_MODEL = "claude-haiku-4-5-20251001"
CODEX_TEST_MODEL = "system.ai.gpt-6-luna"
COPILOT_GPT_TEST_MODEL = "system.ai.gpt-6-luna"
# Open models Copilot calls on Chat Completions, one per family ug registers.
COPILOT_GLM_TEST_MODEL = "system.ai.glm-5-2"
COPILOT_KIMI_TEST_MODEL = "system.ai.kimi-k3"
COPILOT_DEEPSEEK_TEST_MODEL = "system.ai.deepseek-v4-1-flash-1017"
# Model families with public names. Anyone can read this suite's logs and artifacts, and a listing
# can hold a model that isn't announced, so other names are removed from both.
PUBLIC_MODEL_FAMILIES = (
    "amazon-",
    "claude-",
    "deepseek-",
    "gemini-",
    "gemma-",
    "glm-",
    "gpt-",
    "grok-",
    "kimi-",
    "llama-",
    "meta-llama-",
    "qwen",
)

# Models Copilot is offered because of what the listing says, not their names.
# Amazon Ergo rejects the `temperature: 0` that Copilot sent before 1.0.106, ug's minimum version.
COPILOT_LISTED_TEST_MODELS = (
    "system.ai.grok-4-7",
    "system.ai.qwen35-122b-a10b",
    "system.ai.amazon-ergo-1-0",
)

# A ChatGPT-supported model for the relay inference check.
CODEX_RELAYED_MODEL = "gpt-6-luna"

COPILOT_HEADLESS_FLAGS = (
    "--allow-all-tools",
    "--output-format",
    "json",
    "--no-auto-update",
    "--disable-builtin-mcps",
)

MANAGED_CLAUDE_PROVIDER_SERVICE = "main.ucode.dont_delete_ci_company_anthropic_mps"
MANAGED_CODEX_PROVIDER_SERVICE = "main.default.ci_e2e_openai_mps"
