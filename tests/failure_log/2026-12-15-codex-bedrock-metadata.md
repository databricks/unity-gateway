- date: 2026-12-15
- test: `tests/test_codex_catalog.py::test_provider_qualified_gpt_uses_native_metadata`
- kind: caught regression
- PR: #2411

Dotted Bedrock GPT IDs and provider-qualified targets received the generic 32K
context window and `none` reasoning instead of their bundled Codex metadata.
Seven new cases failed before the production fix. Normalize qualified GPT
identities for metadata matching without changing request slugs or inferring
destinations from three-part custom service names. Tracks ES-2427957.
