- date: 2026-12-11
- test: `tests/test_cloud.py::test_probe_reports_the_applied_config_and_keeps_stdout_a_single_json_object`, `tests/test_cloud.py::test_probe_reports_a_policy_newer_than_this_build_as_an_error`, `tests/test_cloud.py::test_probe_reports_an_expired_credential_without_starting_a_login`
- kind: change detector
- PR: #2346

The probe now reads a `--use-pat` profile's PAT instead of asking `databricks auth token`, which only
knows OAuth. The two tests' fake Sandbox profile held a token but no `auth_type = pat`, which is
not what a `--use-pat` Sandbox profile looks like, so the probe reported "credential expired". The
fixture now writes `auth_type = pat` and fakes the CLI's profile listing, as the real profile does.

The expired-credential test also simulated expiry by failing `databricks auth token`, the path a
PAT profile no longer uses; it now has the workspace reject the PAT with HTTP 401, which is what
"credential expired" means for a PAT.
