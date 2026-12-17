- date: 2026-12-14
- test: `.github/workflows/integration.yml::Build and validate observed desktop model ledger`
- kind: test bug
- PR: #2231

The new v1 Desktop fixture used GLM 5.3 Flash, but the traffic-ledger lane guard still derived its
desktop model set only from `managed_workspace_default`. GLM therefore appeared unmapped. The v1
fixture also offered GPT-6 Luna, which belongs to the smart-routing fixture and would create a
cross-lane overlap if selected. The lane guard now includes `codex_desktop_v1`, and that fixture's
second model is non-overlapping GPT-5.6 Terra.
