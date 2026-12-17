- date: 2026-11-30
- test: `tests/test_agent_claude.py::TestGatewayModelsCache`
- kind: test bug
- PR: #1951

Windows unit jobs had no installed Claude binary; the cache tests now isolate executable resolution while retaining actual cache replacement and failure behavior.
