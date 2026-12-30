- date: 2026-12-18
- test: `tests/test_cloud.py::test_fresh_interactive_session_uses_created_sandbox_identity`
- kind: test bug
- PR: #2491

The test patched Sandbox creation to return only a name. #2489's create path now waits until the
Sandbox is running, which polls the fake CLI for a state it was never given. The test provides the
running state, without touching the product code.
