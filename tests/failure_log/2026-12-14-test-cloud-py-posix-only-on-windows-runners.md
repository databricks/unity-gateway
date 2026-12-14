- date: 2026-12-14
- test: `tests/test_cloud.py::test_second_signal_during_delete_still_deletes`
- kind: test bug
- PR: #2344

Windows unit shards ran cloud tests that deliver real POSIX signals, read the Sandbox probe's `$HOME` configuration, and check terminal line handling. `ug cloud` refuses Windows, so those tests now skip there; the Windows refusal itself stays covered.
