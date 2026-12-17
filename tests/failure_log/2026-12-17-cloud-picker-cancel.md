- date: 2026-12-17
- test: `tests/test_cloud.py::test_picker_filters_unavailable_sessions_and_cancels_without_attaching`
- kind: caught regression
- PR: pending

Cancelling the picker raised a Typer exit inside the discovery error handler. The handler
turned cancellation into an empty error with status 1. The picker now returns no selection
and the command exits normally without attaching to a terminal.
