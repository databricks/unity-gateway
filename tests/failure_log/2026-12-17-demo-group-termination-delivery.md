- date: 2026-12-17
- test: `tests/test_smart_router_demo_review.py::test_standalone_candidate_timeout_kills_its_group`
- kind: test bug
- PR: pending

An immediate grandchild-state assertion raced asynchronous SIGKILL delivery after
its direct parent had already been reaped. The child was confirmed absent after
the failure. The assertion now waits at most five seconds for actual termination
(or a zombie awaiting the OS reaper), retaining the same no-running-descendant
requirement. No production cleanup behavior or test outcome was weakened.
