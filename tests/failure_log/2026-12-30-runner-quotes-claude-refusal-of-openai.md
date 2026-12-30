- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_ugs_refusal_of_a_provider_is_quoted_and_not_retried` (the `claude` cases)
- kind: change detector
- PR: #2833

The `claude` cases used an OpenAI service to check that ug's own refusal is quoted. Claude now
takes OpenAI services, so the runner treats the gateway's Messages refusal there as a gateway
answer and never launches ug. The cases now use a Gemini Enterprise service, which Claude still
refuses, and the direct-check assertion follows that service's API.
