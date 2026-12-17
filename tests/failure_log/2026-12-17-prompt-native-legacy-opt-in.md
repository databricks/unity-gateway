- date: 2026-12-17
- test: `tests/test_codex_owner_contract.py::test_prompt_route_revision_native_at_half_the_root`
- kind: caught regression
- PR: #2475

The revision-gated prompt route must keep the existing no-selector opt-in until retirement. A shared prompt predicate now drives both routing and the native instruction, so legacy turns still honor explicit user requests. The tests cover both harnesses.
