- date: 2026-12-17
- test: `tests/test_cowork_routing.py::test_spawn_attachment_payload_follows_the_configured_revision`
- kind: caught regression
- PR: #2475

A Cowork config without a recorded revision inherited a capable shell revision and sent attachment context. A malformed revision could instead prevent its routing request. Treat missing and non-string revisions as empty so only a saved string revision enables the resolver. The tests reproduce both cases with a capable shell revision and require both routing requests to complete.
