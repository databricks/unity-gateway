- date: 2026-12-15
- test: `tests/test_copilot_seat_relay.py::TestLifecycle::test_remove_takes_the_listener_and_the_service_out`
- kind: change detector
- PR: #2420

Last-listener removal now passes `require_stopped=True` so service-stop failures propagate before saved state is deleted. The fake service manager's `remove` callback still accepted only the old positional argument and failed before simulating removal. It now accepts the optional removal policy keyword.
