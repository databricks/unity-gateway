- date: 2026-12-28
- test: `tests/test_agent_codex.py::TestWriteConfigBackup::test_clear_model_preferences_does_not_back_up_generated_profile`
- kind: change detector
- PR: #2732

ug now tells its own Codex profile from the user's by its content instead of a saved record. The
test's "generated" profile had no `model_provider`, which every profile ug writes has, so it counted
as the user's and was backed up. The test now uses a realistic generated profile and no record.
