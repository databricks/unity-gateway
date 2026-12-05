- date: 2026-12-05
- test: `tests/test_macos_cowork_harness.py::test_restart_between_lifecycle_stages_is_not_lost_or_consumed_twice`
- kind: test bug
- PR: #2156

CI run 47576554883, Windows shard 43/64 job 145851185919, failed because the test
entered the native macOS probe lifecycle and referenced `signal.SIGALRM`, which Windows
does not provide. The earlier private-ledger fixture replacement introduced this platform
dependency. Apply the same POSIX gate as the existing native probe lifecycle cases; keep
cross-platform restart-state tests enabled and retain the real lifecycle case on POSIX.
No application behavior or Windows recovery contract changed.
