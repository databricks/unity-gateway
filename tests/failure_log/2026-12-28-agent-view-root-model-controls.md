- date: 2026-12-28
- test: `tests/test_session_controls_per_session.py::test_root_model_recorder_respects_session_controls_from_payload`
- kind: caught regression
- PR: #2672

The root-model recorder read launch defaults before adopting the payload's session ID, so it
published a model when that agent-view session had turned routing off. Adopting the ID before
checking session controls prevents the publication.
