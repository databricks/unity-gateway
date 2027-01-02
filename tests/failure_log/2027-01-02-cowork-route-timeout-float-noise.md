- date: 2027-01-02
- test: `tests/test_cowork_routing.py::test_hook_routes_preserves_assignment_and_records_model[True-system.ai.claude-haiku-4-5-Agent]`
- kind: test bug
- PR: #2865

On Windows (main run 53282880302, job 165009515524) the routes:select timeout read
`10.000000000000028 <= 10.0`. The coarse monotonic clock reported no elapsed time, so float
rounding of `deadline - time.monotonic()` landed just above the 10 s spawn budget. The upper
bound now allows 1e-6 of float noise, as in #2817; the lower bound is unchanged.
