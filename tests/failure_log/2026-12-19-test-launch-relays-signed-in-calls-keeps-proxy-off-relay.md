- date: 2026-12-19
- test: `tests/test_agent_copilot.py::TestSeatRelayJourney::test_launch_relays_the_signed_in_calls_and_keeps_a_proxy_off_the_relay`
- kind: test bug
- PR: #2579

Failed on Windows unit shard 13/64 with `TimeoutError` on the first relayed `/meta` request (run 50480168857). The relay's first gateway call asked GitHub for the caller's Copilot API host, which the test never stubbed, so the lookup ran live. On Windows the proxy probe starts PowerShell, which can exceed the test's 5s timeout. The test now injects the host, as the other relay tests do; the product code is unchanged.
