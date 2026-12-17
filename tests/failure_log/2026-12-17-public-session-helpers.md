- date: 2026-12-17
- test: `tests/test_codex_smart_routing_v2.py::TestLaunchCodex`
- kind: change detector
- PR: #2477

The pruning cases still patched private names after the session-root and
process-liveness helpers became public for remote discovery. Update their patch
targets to the public names. The existing assertions continue to protect live
sessions, symlink boundaries and cleanup after one directory cannot be removed.
