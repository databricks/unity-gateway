- date: 2026-12-29
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_session_commands`
- kind: pending investigation
- PR: #2683

Run 52457992831 stopped after the first completed child's routing assertion,
leaving off/on-again attribution and independent-chat checks unobserved. The
protected-assignment routing and later native settings changes remain unresolved.

Use built-in pytest subtests for completed-task routing checks, the history-ID
prerequisite and exact settings comparison. Every failed check still fails the
run; missing IDs cannot count as completed detail lookups. Keep incomplete-task,
command-receipt and model failures immediate. Continue only the already-planned
independent controls and chat checks, with no task retries, settings exemption or
routing fallback. This improves evidence coverage and does not fix native routing.
Repeat the exact settings comparison after chat isolation as well, and explicitly
disable this journey's functional rerun so failed checks cannot replay its prompts.
