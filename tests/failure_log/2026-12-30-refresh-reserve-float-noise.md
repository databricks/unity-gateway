- date: 2026-12-30
- test: `tests/test_cli.py::TestSubcommandRouting::test_mod_spawn_respects_native_cutoff_and_refresh_reserve[refresh-reserve-fits]`
- kind: test bug
- PR: #2817

On Windows (PR #2816, job 163053289289) the refresh reserve read `5.000000000000028 <= 5`. The coarse
monotonic clock reported no elapsed time, so float rounding of `deadline - time.monotonic()` landed
just above the 5 s reserve. The upper bound now allows 1e-6 of float noise; the lower bound is
unchanged.
