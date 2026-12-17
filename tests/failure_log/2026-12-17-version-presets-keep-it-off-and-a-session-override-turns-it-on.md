- date: 2026-12-17
- test: `tests/test_attachment_context_routing.py::TestPayloadDegradation::test_version_presets_keep_it_off_and_a_session_override_turns_it_on`
- kind: change detector
- PR: #2512

The test pinned the flag as a preset- and session-controlled opt-in. The key
left the preset grid and the session controls — the revision's capability
decides, and the inherited flag only opts out — so both halves fail on the
correct change. Deleted; capable-revision sends are covered by the transport
tests in `tests/test_attachment_context_routing.py`, preset expansion leaves
the exported opt-out intact in
`tests/test_smart_routing_config.py::test_attachment_opt_out_survives_version_expansion`,
and the revision gate by `test_a_revision_without_attachment_context_sends_nothing`.
