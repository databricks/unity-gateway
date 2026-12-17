- date: 2026-12-17
- test: `tests/test_attachment_context_routing.py::TestPayloadDegradation::test_installed_resolver_stays_off_without_the_opt_in`
- kind: change detector
- PR: #2512

The test pinned the attachment flag's opt-in: an installed resolver ran only
with `=1` exported. Attachment context now follows the selected revision's
capability, so a capable session runs the resolver with no flag set, and the
flag's off values are the privacy tombstone. Deleted; the revision gate is
covered by `test_a_revision_without_attachment_context_sends_nothing` and the
exported opt-out by the `TestPayloadPrivacy` spawn-hook tests.
