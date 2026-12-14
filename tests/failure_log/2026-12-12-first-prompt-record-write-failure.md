- date: 2026-12-12
- test: `tests/test_claude_pty_replay.py::TestOnSubmittedPromptCallback::test_record_write_failure_still_routes_and_replays`
- kind: caught regression
- PR: #2335

A failed pending-record write stopped the hold server, and a failed claim-record write allowed the first prompt without routing. The hold now continues routing when those writes fail, while a live-socket check distinguishes an active hold from an orphaned socket.
