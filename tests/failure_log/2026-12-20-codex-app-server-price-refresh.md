- date: 2026-12-20
- test: `tests/test_codex_savings.py::test_orchestrated_app_server_does_not_wait_for_trickling_prices[system.ai.gpt-6-luna]`
- kind: test bug
- PR: #2583

On a cold Windows worker, initializing the HTTP transport consumed the 200 ms refresh budget before the query returned 404, so the legacy GET never began and the test failed before exercising a trickling response. The loopback fixture now initializes the real transport before timing the launch and verifies which GET is held. The launch deadline and its assertions are unchanged.
