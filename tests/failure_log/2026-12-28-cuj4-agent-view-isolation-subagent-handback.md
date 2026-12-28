- date: 2026-12-28
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py::TestCujSmartRouting::test_claude_agent_view_session_toggle_does_not_disable_sibling`
- kind: test bug
- PR: #2672

The test failed on every run: it waited out its 240-second poll for the routed session to finish
although that session had answered within 15 seconds. A job dispatched from the agent view runs its
subagent in the background, so the session's final answer comes after the subagent's hand-back
message, which `completed_turn` reads as the start of a new user turn. It matched only the "Waiting
for the subagent" text and never the file's value. The test now looks for an answer with the value
anywhere in the session. The launch-options check from the separate agent-view launch test moved
into this one, so a single `ug claude agents` launch covers both, and the journey runs under the
default Smart Router configuration rather than `subagent_orch_v0`.
