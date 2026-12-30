- date: 2026-12-18
- test: `tests/test_agent_claude.py::TestClaudeLaunch::test_bookmarks_survive_routing_setup_fallback`
- kind: change detector
- PR: #2491

Bookmarking no longer installs agent hooks, so the hook fallback test is obsolete. Terminal
wrapper start and exit tests cover bookmarking independently of routing setup.
