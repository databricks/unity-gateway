- date: 2026-12-29
- test: `tests/test_provider_models.py::TestManagedWholeService` (three cases)
- kind: change detector
- PR: #2778

The cases stub `model_sources.list_provider_service_models` with a lambda that takes only
positional arguments. #2778 makes `model_sources` pass the keyword `every_api`, so Copilot and VS
Code list both of a Bedrock service's catalogs. The stub then raised `TypeError` before the
behavior under test ran. The stub now also accepts keywords; the assertions are unchanged.
