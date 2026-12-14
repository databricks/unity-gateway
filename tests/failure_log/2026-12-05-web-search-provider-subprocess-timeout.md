- date: 2026-12-05
- test: `tests/test_claude_search_provider.py::test_only_verified_override_suppresses_marked_helpers[project-external]`
- kind: pending investigation
- PR: #2140

The ownership matrix timed out waiting for a CLI subprocess on Windows in [run 47503192376](https://github.com/databricks/unity-gateway/actions/runs/47503192376/job/145621652793). It was removed; focused in-process checks retain ownership and suppression coverage, while installation and gateway tests exercise standalone subprocesses. Concurrent helpers with different providers are no longer covered. The original process stall was not established.
