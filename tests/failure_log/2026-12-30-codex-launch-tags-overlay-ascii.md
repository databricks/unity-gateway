- date: 2026-12-30
- test: `tests/test_agent_codex.py::TestCodexLaunch::test_launch_overlay_adds_isaac_launch_tags`, `tests/test_request_tags.py::TestWithIsaacLaunchTags::test_result_is_ascii`
- kind: caught regression
- PR: #2786

Isaac's launch tags reached only `UG_CODEX_REQUEST_TAGS`, so an unlocked provider's `-c` header still sent the unmerged tags, and a non-ASCII launch value was serialized as raw UTF-8, which Codex drops. The merge now also updates the overlay header and keeps JSON escaping.
