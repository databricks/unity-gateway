- date: 2026-12-10
- test: `tests/test_codex_owner_contract.py::test_claude_context_fits_claude_codes_additional_context_limit`
- kind: test bug
- PR: #2201

CI restores a virtualenv keyed by dependency files, whose packaged skills can still be
main's old 16K copy. The test now copies the current checkout's shipped Claude skill into
the long install path before invoking the real hook. It measures the delivered context,
including its id, without reserving that id twice. Prompt, compact and resume outputs
must fit the 10K cap with at least 200 characters of headroom. JUnit records both sizes.
