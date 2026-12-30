- date: 2026-12-29
- test: `tests/test_agent_antigravity.py::TestLaunch::test_provider_launch_routes_to_pinned_target`
- kind: change detector
- PR: #2789

A provider launch now looks up the service to choose the Gemini or Chat Completions wire, so the test reached a real token lookup. It now stubs the service as a Gemini Enterprise one and also asserts the wire and gateway path. `test_workflows_offer_every_listed_provider` now accepts the new `antigravity` provider rule.

`tests/test_cli.py` (`_launch_policy_patches` and `TestGeminiProviderLaunch._launch`) also stubs `gemini_provider_service`, because a Gemini API launch now fetches its provider service once in cli.py and passes it on, so it no longer looks the service up inside `resolve_gemini_provider_model`.
