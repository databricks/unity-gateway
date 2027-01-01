- date: 2026-12-30
- test: `tests/test_ci_unit_shard.py::test_unavailable_identity_fails_worker_and_cleanup`
- kind: pending investigation
- PR: #2683

Run 52845225230 Windows shard 30 retained worker exit 0, gate 0 and 175 passing
JUnit cases, then its separate cleanup step returned 1. No fixed metadata
identified an identity query, ownership refusal or termination failure. The actual
Windows cause remains unknown; passing tests do not make cleanup successful.

Add only fixed GitHub Actions error annotations at existing cleanup failure paths.
The trusted unit_cleanup marker includes child/worker target when known and a
bounded reason: identity_query_indeterminate, identity_mismatch,
taskkill_still_live, taskkill_timeout or process_group_mismatch. Exceptions reaching
the existing public catch expose only exception_os_error, exception_value_error
or exception_key_error. No PID, creation identity, paths, arguments, environment,
private state or error message is emitted. Annotation write failures do not
replace the original result. Successful cleanup remains silent.

A real closed-stdout regression also caught buffered annotation printing changing
the intended status 1 to interpreter shutdown status 120. The fixed annotation
uses one bounded, unbuffered write, with OS/write errors contained. This is a local
observer-safety regression, not the observed Windows cleanup cause.

Extend existing real cleanup and native OS-boundary tests for reason/privacy,
confirmed exit, reused identity, unavailable queries, process-group refusal and
bounded termination waits. Existing assertions, ownership checks, exception
contracts, status, signals and timeout values stay intact. Snapshot contents,
original coverage reports, replay, selection, workflow and product code do not
change. Local deterministic annotation checks are not actual Windows cause proof;
the next published run must retain the fixed annotation before diagnosis.
