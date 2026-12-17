- date: 2026-12-10
- test: `tests/test_skills.py::test_orchestrator_context_is_injected_after_a_malformed_parent`
- kind: caught regression
- PR: #2201

A newer `last-prompt` record with a null, list, number or object `leafUuid` fell back to
the newest abandoned branch, whose old delivery could suppress the full workflow.
The branch walker now rejects present non-string leaf metadata. The existing explicit
nil-UUID sentinel still uses the newest linked entry. The parameterized regression
checks each malformed value through the real orchestration hook.
