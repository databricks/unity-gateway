- date: 2026-12-09
- test: `tests/test_copilot_app_plugin.py::TestSyncLock::test_waits_for_an_extension_then_gives_up`
- kind: change detector
- PR: #2255

The test held the lock as owner `1234-extension`, a pid that isn't running. A lock whose owner has
exited is now stale at once, so ug took it over. The test now names a live owner (its parent
process), which still makes ug wait and give up.
