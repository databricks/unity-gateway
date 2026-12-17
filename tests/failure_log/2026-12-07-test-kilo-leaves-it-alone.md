- date: 2026-12-07
- test: `tests/test_opencode_family_write.py::TestDatabricksOpenaiRemoval::test_kilo_leaves_it_alone`
- kind: change detector
- PR: #2205

The test pinned that Kilo kept an existing `databricks-openai` provider in `kilo.json` while
OpenCode removed it. PR #1913 kept it on purpose, because ug did not write that provider for Kilo.
This change reverses that decision: both agents now write `databricks-openai` and remove every
managed provider id before merging the overlay, so the test failed. The class was deleted;
`TestStaleProviderCleanup` now lists `databricks-openai` and covers both agents.
