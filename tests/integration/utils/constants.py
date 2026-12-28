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
# Copilot calls Gemini on the Anthropic Messages API.
COPILOT_GEMINI_TEST_MODEL = "system.ai.gemini-3-8-flash"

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
