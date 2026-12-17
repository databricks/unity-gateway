- date: 2026-12-17
- test: `tests/test_codex_first_prompt_util.py::test_prints_the_routed_codex_model`
- kind: change detector
- PR: #2475

Revision-gate I/O now consumes part of the routing request budget. Check that the request has a positive timeout no greater than its original budget, rather than requiring the full budget after that work.
