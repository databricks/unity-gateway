- date: 2026-12-15
- test: `tests/test_codex_first_prompt_util.py::test_signs_in_through_the_databricks_cli_like_its_launch`
- kind: test bug
- PR: #2426

The test replaced the CLI token function with a fake that didn't accept the new minimum-lifetime keyword, so the launch failed with a TypeError before reaching the assertions. The fake now accepts the keyword; the sign-in behavior it checks is unchanged.
