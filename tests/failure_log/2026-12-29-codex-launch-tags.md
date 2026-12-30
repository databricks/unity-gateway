- date: 2026-12-29
- test: `tests/test_agent_codex.py::TestCodexLaunch::test_launch_overlay_adds_isaac_launch_tags`
- kind: caught regression
- PR: #2786

A locked managed Codex provider sent only the static request tags from `UG_CODEX_REQUEST_TAGS`. The exported tags now merge Isaac's launch attribution from `ISAAC_REQUEST_TAG_EXTRAS`.
