- date: 2026-12-17
- test: `tests/test_cloud.py::test_lost_script_connection_prints_transcript_shortcut`
- kind: caught regression
- PR: #2487

After a disconnect on an image without live terminals, the hint still offered the live
picker. It now names the agent that can reopen the saved transcript.
