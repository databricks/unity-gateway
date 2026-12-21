- date: 2026-12-17
- test: `tests/test_cloud.py::test_picker_prefers_remote_details_and_ignores_invalid_metadata`
- kind: test bug
- PR: #2487

The cancellation assertion saw the SSH command the fixture used to launch a test agent.
Clear the recorded command after setup so the assertion checks only the picker.
