- date: 2026-12-19
- test: `tests/test_codex_catalog.py::test_gpt_named_custom_service_does_not_infer_destination`
- kind: change detector
- PR: #2411

Rebasing #2411 onto #2559 failed three cases (`main.team.gpt-5-6-sol`, `main.team.gpt-5.6-sol`,
`main.openai.gpt-5.6-sol`). The test still pinned the pre-#2559 unknown-model fallback of a
32,768-token window and `none` reasoning. #2559 deliberately changed that fallback to
`catalog._DEFAULT_CONTEXT_WINDOW` with `medium` as the default, so the test now expects those
values. The test still asserts that the custom service does not inherit a destination's metadata.
