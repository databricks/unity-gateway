- date: 2026-12-17
- test: `tests/test_cloud.py::test_bookmark_only_saves_exact_session_metadata`
- kind: caught regression
- PR: #2491

An untitled session delayed every Stop by two seconds. An existing digest now skips the
title delay, while later hooks still pick up title changes.
