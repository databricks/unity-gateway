- date: 2026-12-23
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::manual replacement (open) ends superseded Auto preparation without a failure toast`
- kind: caught regression
- PR: #2484

On `af60af15`, an `/isaac-feedback` report that replaced a preparing Auto turn-off
form made the superseded Auto request toast "Could not open the feedback form".
The open, cancel and escape cases failed. A superseded Auto request now ends
without a message while still releasing its routing-off request.
