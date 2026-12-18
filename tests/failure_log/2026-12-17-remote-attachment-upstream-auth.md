- date: 2026-12-17
- test: `tests/test_codex_remote_savings.py::test_remote_attachment_keeps_server_auth_separate`
- kind: caught regression
- PR: #2477

An unauthenticated app-server received the local listener's generated bearer after
discovery succeeded without credentials. The attachment now keeps upstream and
terminal tokens separate. A real loopback server rejects unexpected credentials;
the test also verifies authenticated upstream access and local token enforcement.
