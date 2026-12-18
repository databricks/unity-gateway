- date: 2026-12-17
- test: `tests/test_smart_router_demo_runner.py::test_cli_doctor_does_not_read_demo_content`
- kind: change detector
- PR: #2516

The old assertion depended on demo pricing fields. Check readiness of both installed agents with no demo content.
