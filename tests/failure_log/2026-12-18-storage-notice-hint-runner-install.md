- date: 2026-12-18
- test: `tests/test_cloud.py::test_storage_notice_hint_selects_the_same_target`
- kind: test bug
- PR: #2561

The test set `UG_CLOUD_UG_VERSION=auto` without the `local_ug` fixture, so it inspected the CI runner's real ug install. Windows runners failed to resolve the install's source directory, and Linux pull-request merge checkouts are not on a remote branch, so the test tried to build ug with `uv`. The test now uses `local_ug`, like the other auto-mode tests.
