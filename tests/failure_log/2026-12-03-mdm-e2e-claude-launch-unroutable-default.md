- date: 2026-12-03
- test: `tests/e2e_mdm/test_mdm_provision.py::test_demoted_user_launches_agent[claude]`
- kind: caught regression
- PR: #2013

`ug configure --global` copied the published configuration's wildcard model sources
(`system.ai.*`, `main.default.ks_ug_anthropic.*`) verbatim into Claude's machine-wide
`availableModels` with `enforceAvailableModels: true`. Claude Code matches entries
exactly, so no concrete model was allowed and a plain launch fell back to Claude's
built-in default, which the gateway 404s; the test carried a workaround that pinned
Codex's machine-wide model. #2013 expands wildcard sources before writing the
machine-wide files, and #1412 drops the workaround and asserts no `availableModels`
entry contains `*`.
