- date: 2026-12-07
- test: `tests/test_managed_resolve.py::TestManagedUnservableModels::test_opencode_gpt_only_is_unservable`
- kind: change detector
- PR: #2205

The test pinned that a managed OpenCode list naming only `system.ai.gpt-5` was unservable because
OpenCode had no GPT provider. That described a missing provider, not a requirement. The managed
path now puts GPT models in the `openai` bucket, so the list is servable and the test failed. It
became `test_opencode_gpt_oss_only_is_unservable`: gpt-oss lists only mlflow routes and the GPT
provider leaves it out, so a gpt-oss-only list is still reported.
