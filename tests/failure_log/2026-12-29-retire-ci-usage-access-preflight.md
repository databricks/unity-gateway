- date: 2026-12-29
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_usage_schema`
- kind: test bug
- PR: #2683

The temporary metadata-only SQL preflight required SELECT access that the native
CI principal does not have. It failed with INSUFFICIENT_PERMISSIONS / SQLSTATE
42501 while an approved local profile could query the same CI workspace.

The author explicitly approved removing this temporary access check and its two
collection expectations. Keep all native behavior tests and strict settings
assertions. Document separate read-only schema and actual usage verification in
the same workspace, including every matching invocation and explicit DISABLED
attribution while off. Both complete native journeys and correlated usage remain
required; removing the access preflight does not establish native acceptance.
