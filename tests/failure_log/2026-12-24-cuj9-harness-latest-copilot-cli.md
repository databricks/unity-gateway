- date: 2026-12-24
- test: `tests/e2e_cuj/test_cuj9_model_sources.py::TestModelSources::test_sources_codex_smart_router_usage[*]`
- kind: test bug
- PR: #2681

The harness-latest cujs lane installs only the Claude Code and Codex CLIs, and #2537
opted this Codex test into that lane. CUJ9's module-level autouse fixture
`clean_source_case` pulls in the class-scoped `source_contract`, whose first gate is
`assert shutil.which(COPILOT)`, so every parametrization errored at setup with
"Install the pinned Copilot CLI before running CUJ9" — deterministically, from the
first run after the opt-in (2026-12-22) — while the test itself never launches
Copilot. The fix adds `@github/copilot@$COPILOT_VERSION` to the lane's install step,
matching what the other harness-latest lanes already install.
