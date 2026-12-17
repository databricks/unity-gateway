- date: 2026-12-10
- test: `tests/test_cli.py::TestWarmClaudeLaunchGatewayVerification::test_server_side_search_caches_verification_without_saved_model`
- kind: caught regression
- PR: #2270

With managed Claude defaults and effective server-side web search, the first launch correctly
skipped web-search model discovery and saved a successful gateway verification. After clearing
the process caches, a second launch still sent the probe because the cached-verification predicate
treated the intentionally unsaved web-search model as requiring a probe, even though this launch
also skipped web-search discovery. Use `search_model_required` consistently for discovery and
verification reuse so an intentionally absent model does not force another probe.
