- date: 2026-12-18
- test: `tests/test_smart_router_demo_interactive.py::test_failed_preparation_removes_sample_project[readiness]`
- kind: caught regression
- PR: #2555

Windows left the failed project's directory behind when raw tree removal
encountered read-only Git objects. Use TemporaryDirectory.cleanup for
preparation failures. Disarm cleanup when handing off the editable copy.
