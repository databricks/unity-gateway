- date: 2026-12-15
- test: `tests/test_cloud.py::test_the_ug_line_goes_to_stderr_and_headless_stdout_stays_clean`
- kind: change detector
- PR: #PENDING

The line the test looked for changed from `(installed to match your local ug)` to auto's fallback wording; the assertion now matches `predates ug cloud`, keeping the stdout/stderr split as the pinned behavior.
