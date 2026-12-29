- date: 2026-12-29
- test: `tests/test_provider_models.py` (cases that use the `workspace` fixture's listing stub)
- kind: change detector
- PR: follow-up to #2778

The `workspace` fixture stubs `provider_models.list_provider_service_models` with a lambda that
takes only positional arguments. OpenCode, Kilo and Pi now pass the keyword `every_api`, so they
list both of a Bedrock service's catalogs. The stub would then raise `TypeError` before the
behavior under test ran. The stub now also accepts keywords; the assertions are unchanged.
