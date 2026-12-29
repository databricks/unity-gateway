- date: 2026-12-29
- test: `tests/test_smart_router_feedback.py::test_native_usage_binds_report_to_the_calling_root_and_turn`, `test_native_usage_adds_the_session_link_only_for_an_https_base[None-None]`, `test_native_usage_does_not_block_routing_changes[on/off]`
- kind: test bug
- PR: #2683

Four native usage tests inherited a launch-only `SMART_ROUTER_USAGE_BASE_URL`
from the test runner. A configured HTTPS base correctly appended a session link,
but these cases expected an unlinked report. Main has the same link behavior and
exact report expectations. Clear the optional environment variable in the shared
feedback fixture; link scenarios still set their own explicit values. All report,
concurrency, authentication, and routing-control assertions remain unchanged.
