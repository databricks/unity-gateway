- date: 2026-12-29
- test: `tests/test_claude_smart_routing_v2.py::test_guard_without_the_revision_record`
- kind: change detector
- PR: #2782

The test expected a mod verdict of ON to be re-read: after routing was disabled, a `_guarded: true`
spawn had to fall back to `routing_skip`. A verified verdict is now trusted for its own call and
the Python gate no longer re-reads controls for it, so the spawn is denied on its 503 as the verdict
says. The disabled session is still honored on the next call, which the test now checks without a
verdict.
