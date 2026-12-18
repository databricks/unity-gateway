- date: 2026-12-17
- test: `tests/test_smart_router_demo_session_integrity.py::test_shipped_tasks_and_reference_solutions`
- kind: caught regression
- PR: #2516

Windows checkout converted blank context lines in the demo patches to CRLF.
Git rejected four tasks as corrupt, including the pagination setup in the quick demo.
Keep patches and the files they apply to in LF format on every checkout.
