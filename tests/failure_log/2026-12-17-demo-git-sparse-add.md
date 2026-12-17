- date: 2026-12-17
- test: `tests/test_smart_router_demo.py::test_git_source_defers_all_verifiers_and_never_fetches_solution_blob`
- kind: caught regression
- PR: pending

Git sparse-checkout add inherits non-cone mode and does not accept --no-cone. Removing that unsupported add flag lets deferred verifiers download without materializing solutions.
