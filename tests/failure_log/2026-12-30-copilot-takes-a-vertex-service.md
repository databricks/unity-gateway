- date: 2026-12-30
- test: `tests/test_databricks.py::TestServiceUsableForTool::test_only_pi_takes_a_vertex_service[copilot]`
- kind: change detector
- PR: #2815

The test listed `ug copilot` among the agents that can't use a Gemini Enterprise service. Copilot
now uses that service's Gemini API models on Chat Completions, so the test, renamed
`test_only_pi_and_copilot_take_a_vertex_service`, checks that Pi and Copilot take one and OpenCode
and Kilo still don't.
