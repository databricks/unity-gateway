- date: 2026-12-13
- test: `Agent launch tests · Gemini · Windows` (ci.yml step "Pin the Gemini CLI to the newest supported release")
- kind: test bug
- PR: #0

Run 49171158985 on main (7a965288) failed before any test ran: the pin step took 64s (17-33s on
the 15 previous Windows runs, including the install) and `latest_working_version()` returned
nothing, so the step refused to run the lane. The same commit passed an hour earlier. The single
`npm view @google/gemini-cli versions` read has a 15s budget and returns no versions on a
timeout, so one slow registry response failed the lane. Both ci.yml and scheduled-flaky-tests.yml
now retry that idempotent read twice (after 10s and 30s) and still fail closed when every attempt
is empty. `tests/test_integration_contract.py::test_gemini_pin_retries_an_empty_npm_listing`
runs the step script with stubbed tools.
