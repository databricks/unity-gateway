- date: 2026-12-02
- test: `tests/test_published_agent_config.py::TestClaudeFile::test_gateway_policy_and_native_settings` and native Codex composition tests
- kind: caught regression
- PR: #2003

Native-settings extraction initially read the wire wrapper after normalization, dropping
Claude and Codex values. The fix reads the normalized per-agent variant keys. Existing
expectations remain unchanged.
