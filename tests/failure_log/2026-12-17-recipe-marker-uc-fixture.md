- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_default_model_reaches_the_gateway_request_body`
- kind: change detector
- PR: #2470

The routed fixture used bare legacy models while expecting UC recipe attribution. It now selects UC models and checks the model switch on the wire.
