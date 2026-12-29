- date: 2026-12-29
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_session_commands`
- kind: pending investigation
- PR: #2683

Run 52440480553 first observed changed marketplaces/plugins settings after a
status command. Native config/batchWrite and plugin/install requests appeared
before thread/start, but the old diagnostic did not record their completion.
This establishes a readiness observation gap, not the exact writer or cause.

Pinned native source awaits plugin/config writes before returning their RPC
reply. The harness now waits for complete bounded activity records from the
actual adapter processes before taking its one-time settings baseline. Missing,
invalid, capped, or incomplete activity cannot satisfy readiness. Outstanding
writes must finish within the setup bound. The same exact final byte assertion
still covers all settings during the command journey; no root is exempted.

Reader cases retain an earlier zero before a later pending write to reject false
readiness. Other cases cover matched completion, lost tracking, record limits,
missing activity, and invalid counts. Actual startup timing and native acceptance
remain to be established by the next pinned UI run.
