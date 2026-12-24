- date: 2026-12-24
- test: `tests/test_codex_desktop_controls_recovery.py::test_native_notification_mcp_and_unrelated_writes_keep_thread_controls_working`
- kind: caught regression
- PR: #2683

Validated native adapter records showed thread/start failing the settings_changed
guard for notify, mcp_servers and unrelated root settings. Comparing almost the
entire merged native config incorrectly treated ordinary Desktop preferences as
changes to the routing binding. New controlled regressions reproduced refusal at
both thread start and the next turn before the production fix.

Binding comparison now projects only provider/profile, hook, catalog, attribution,
feature and permission roots. Full saved-workspace and managed-policy equality,
every-turn native configuration/provider validation, request/project overrides,
strict thread ownership and cwd checks remain intact. Missing and explicitly null
critical settings remain distinct. Native notifications, MCP and UI preferences
can change without changing the parent model or rewriting native files.

Tests retain every diagnostic case, placing unrelated private keys inside the
critical provider map when asserting refusal/privacy, and repeating mismatches to
exercise the existing record cap. Every critical root still refuses at both thread
start and next turn. Workspace/policy changes and an invalid native provider still
refuse. Controlled local checks do not establish native UI acceptance; the next
pinned Desktop run must verify that separately.
