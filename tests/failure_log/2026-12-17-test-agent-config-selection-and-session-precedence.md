- date: 2026-12-17
- test: `tests/test_smart_routing_config.py::test_agent_config_selection_and_session_precedence`
- kind: change detector
- PR: #2517

The test expected resolved environments to carry the retired effort and
prompt-route keys at `0`. The keys are no longer preset or session-control
keys, so both expected dictionaries drop them; the selection and precedence
order is unchanged.
