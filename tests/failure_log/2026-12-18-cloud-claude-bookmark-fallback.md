- date: 2026-12-18
- test: `tests/test_agent_claude.py::TestClaudeLaunch::test_bookmarks_survive_routing_setup_fallback`
- kind: caught regression
- PR: #2491

Claude routing setup could consume the bookmark marker and then fail, leaving the normal fallback
without hooks. Settings inspection could also consume the marker before launch. The fallback now
retains the hooks and inspection leaves the one-shot marker untouched.
