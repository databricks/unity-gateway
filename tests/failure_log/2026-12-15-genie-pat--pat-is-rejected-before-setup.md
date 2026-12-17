- date: 2026-12-15
- test: `tests/test_agent_genie.py::test_pat_is_rejected_before_setup`
- kind: caught regression
- PR: #2414

A Genie PAT check was placed in the root callback instead of configure. Moving it into configure restores the original launch path and rejects invalid setup before writes.
