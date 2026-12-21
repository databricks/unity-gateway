- date: 2026-12-18
- test: `tests/test_cloud.py::test_bookmark_only_saves_exact_session_metadata`
- kind: change detector
- PR: #2491

The bookmark hook now builds its workspace client from the Sandbox's validated workspace and
mounted credential instead of `WorkspaceClient()`, which reads whatever DATABRICKS_* variables
and profiles are ambient. The test replaced the SDK constructor, and now replaces the hook's
client factory, while a new test checks the binding against conflicting ambient settings.
