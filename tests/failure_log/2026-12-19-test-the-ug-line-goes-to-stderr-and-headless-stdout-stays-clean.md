- date: 2026-12-19
- test: `tests/test_cloud.py::test_the_ug_line_goes_to_stderr_and_headless_stdout_stays_clean`
- kind: caught regression
- PR: pending

Direct calls to the cloud launcher can omit Click metadata. Reading the default prompt
marker unconditionally raised AttributeError before launch. Missing metadata now keeps
the explicitly selected agent.
