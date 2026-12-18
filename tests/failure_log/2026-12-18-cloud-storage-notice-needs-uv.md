- date: 2026-12-18
- test: `tests/test_cloud.py::test_storage_notice_hint_selects_the_same_target`
- kind: test bug
- PR: #2486

The test took the install fallback with the real checkout. A commit that is not on GitHub, as on
every pull request, needs a local `uv build`, and the unit shards have no `uv`. The test now
describes this machine with the `local_ug` fixture, like the other launcher install tests.
