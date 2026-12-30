- date: 2026-12-29
- test: `tests/test_claude_smart_routing_v2.py::test_revision_read_stalled_on_an_empty_catalog_keeps_the_spawn`
- kind: change detector
- PR: #2782

The test asserted only the request count and stdout of a stalled-read empty-catalog spawn, through a
helper that always passed a model. It now runs with an empty catalog and a verified verdict, moves
the clock inside the record read, and asserts the keep with no router request, on both events.
