- date: 2026-12-18
- test: `tests/test_cloud_saved.py::test_start_and_exit_bookmarks`
- kind: change detector
- PR: #2491

Unknown Codex IDs are no longer guessed from rollout timestamps or uploaded as null. The revised
test checks process-associated discovery before exit and the completed bookmark's title.
