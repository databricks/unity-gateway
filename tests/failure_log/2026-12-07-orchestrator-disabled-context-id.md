- date: 2026-12-07
- test: `tests/test_skills.py::test_orchestrator_injects_the_installed_agent_instructions`
- kind: change detector
- PR: #2200

The test compared Claude's disabled context to `DISABLED_CONTEXT` exactly. Claude's
orchestrator context now starts with an id line so a delivered copy can be recognized in the
transcript, so the assertion checks that the context ends with `DISABLED_CONTEXT`.
