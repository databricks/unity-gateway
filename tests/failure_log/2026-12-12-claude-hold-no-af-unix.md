- date: 2026-12-12
- test: `tests/test_claude_prompt_handoff.py::test_missing_socket_family_does_not_claim_a_prompt`
- kind: caught regression
- PR: #2335

A missing hold record caused the socket liveness check to access AF_UNIX on platforms where it is unavailable. The check now returns unowned on those platforms without skipping the portable ownership tests.
