- date: 2026-12-11
- test: `tests/test_cloud.py` `FakeCloud.run` transcript stub
- kind: test bug
- PR: #2344

The fake remote answered every `find … -name <anything>.jsonl` with a transcript, so it masked
B1: `ug cloud resume claude` overwrote the saved session ID with a fresh `--session-id` and the
transcript check passed anyway. The fake now keys remote transcript files by the exact
`<session-id>.jsonl` name the launcher searches for, so the resume tests assert the saved
session is used and `--session-id` is absent.
