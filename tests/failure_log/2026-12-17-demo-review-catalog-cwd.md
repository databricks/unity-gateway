- date: 2026-12-17
- test: `tests/test_cli.py::TestExternalCodexConfigCatalog`
- kind: pending investigation
- PR: pending

Three existing external-catalog cases failed in the broader review gate because
Codex project-config discovery scans cwd ancestors. The same three failures were
reproduced using unchanged main sources under the same checkout cwd. All four
selected baseline cases pass from an isolated scratch cwd. No production change
or weakened assertion was made for these pre-existing cwd/home-config-sensitive
cases; they are reported separately from the demo regression gate.
