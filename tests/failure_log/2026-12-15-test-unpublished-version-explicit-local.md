- date: 2026-12-15
- test: `tests/test_cloud.py::test_unpublished_or_dev_version_without_a_source_refuses_with_guidance`
- kind: change detector
- PR: #PENDING

Same cause as the failed-build test: the refusal moved after Sandbox creation under `auto`. The test passes `--ug-version local` to keep asserting the stop-before-any-Sandbox property.
