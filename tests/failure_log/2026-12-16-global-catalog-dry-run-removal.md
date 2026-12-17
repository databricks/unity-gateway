- date: 2026-12-16
- test: `tests/test_published_agent_config.py::TestRun::test_dry_run_lists_remove_and_unchanged`
- kind: change detector
- PR: #2231

The first configure now needs workspace inventory before the subsequent dry-run removal.
