- date: 2026-12-15
- test: `tests/test_codex_catalog.py::test_provider_qualified_gpt_uses_native_metadata`
- kind: caught regression
- PR: #2411

Dotted Bedrock GPT IDs and provider-qualified targets received the generic 32K
context window and `none` reasoning instead of their bundled Codex metadata.
Seven new cases failed before the production fix. Normalize qualified GPT
identities for metadata matching without changing request slugs or inferring
destinations from three-part custom service names. Tracks ES-2427957.

Review caught version dots being counted as namespace separators. Twelve added
cases failed against the initial patch, covering custom services with dotted
versions and explicit OpenAI provider prefixes with undotted model versions.
Namespace matching now ignores version dots and recognizes provider prefixes.
Four additional cases caught omitted APAC/Australia/Japan and mixed-case
prefixes; these now match the region prefixes already recognized by pricing.

Polly caught metadata-key reuse dropping distinct provider routes from unscoped
native menus. Four menu cases failed before separating route identity from
metadata identity. Only existing native alias keys now deduplicate against
native models; provider prefixes remain part of route identity.
