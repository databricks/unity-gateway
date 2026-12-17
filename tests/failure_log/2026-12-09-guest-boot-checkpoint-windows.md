- date: 2026-12-09
- test: `tests/test_macos_guest_boot_observer.py::test_guest_boot_observer_recovers_a_failed_checkpoint_without_reading_stale_data`
- kind: test bug
- PR: #2258

Windows unit shard 50/64 in run 48365364125 returned `FileNotFoundError` for a path
under a regular file, while Linux returned `NotADirectoryError`. The fixture now injects
one checkpoint permission error at the filesystem boundary and uses a real file thereafter,
so both platforms exercise late checkpoint recovery without relying on OS error mapping.
