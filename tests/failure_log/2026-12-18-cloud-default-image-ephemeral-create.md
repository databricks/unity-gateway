- date: 2026-12-18
- test: `tests/test_cloud.py::test_one_off_default_image_keeps_ephemeral_cli_create`
- kind: change detector
- PR: #2489

The test pinned `databricks sandbox create` with no persistence flag for ephemeral launches on the
default image. The Sandbox service can default such a create to persistent storage, so the product
now always posts an explicit `persistence_enabled`. The test was replaced by
`test_create_posts_explicit_storage_and_optional_image` and
`test_launch_always_sends_explicit_persistence`, which check the request body of the real create.
