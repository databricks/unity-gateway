- date: 2026-12-04
- test: `tests/test_ci_live_contract.py::test_windows_codex_requires_matching_native_payload`
- kind: test bug
- PR: #2082

Run 47250982166, job 144766440411, stopped before tests: npm succeeded but
`codex --version` could not find its optional Windows native payload. Windows
Codex setup now installs the exact platform alias from the installed wrapper's
manifest as a required package before checking the executable. Other agents and
platforms retain their install path. The original npm omission reason and native
Windows verification remain unresolved; setup failure is not retried or hidden.
