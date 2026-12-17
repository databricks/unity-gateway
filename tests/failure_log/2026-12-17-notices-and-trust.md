- date: 2026-12-17
- test: `tests/test_claude_smart_routing_v2.py::test_recent_refresh_failure_skips_the_wait`
- kind: test bug
- PR: #2475

The test stamped the rates-failure marker with `Path.touch()` and relied on the
filesystem clock landing no later than the immediately following `time.time()`; on the
Windows runner the stamp could sit microseconds in the future, which the recency
check's clock-skew guard rejects, so the launch planned its bounded wait (`assert 8 is
None`). The fix pins the stamp's mtime one second in the past with `os.utime`,
removing the race. The same commit's new coverage rides along here: the retired-flag
and attachment `=0` notices each keep their own state-dir marker (tested in both firing
orders), the marker reads and writes are OSError-guarded end to end, the revision record
reads through the controls' shared retrying reader, the resolver trust check covers a
group-writable file or directory, a symlink's target directory and a foreign owner,
refuses the resolver outright on Windows with a platform-specific notice, and clears both
notice markers when the resolver becomes trusted again; Cowork captures the revision and
the `=0` privacy tombstone at configure time and its hooks honor both.

The default revision now carries the per-prompt route and routed effort but not
attachment context (a merely installed resolver never sees a prompt from it;
attachment context is opt-in through the explicit full-capability revisions), the
retired attachment flag's off value is honored in every off spelling through the
shared FALSE_ENV_VALUES, the process flag for the retirement notice is set only
when that notice prints, a dropped session-control key is logged, and the CUJ
child-session assertion depends on the prompt route's verdict.
