- date: 2026-12-12
- test: `tests/test_cowork_session_evidence.py::test_session_selection_rejects_a_recently_rewritten_task_with_a_different_nonce`
- kind: caught regression
- PR: #0000

Session selection admitted only transcripts with `st_mtime >= startedAfter`. On filesystems whose mtime
trails `datetime.now()`, a transcript written right after the task started got an mtime 1-7 ms before
the start time (100 of 100 samples on /ephemeral), so the current session was skipped. Selection now
allows 2 s of slack; the prompt nonce still rejects stale transcripts.
