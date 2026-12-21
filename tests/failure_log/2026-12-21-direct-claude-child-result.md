- date: 2026-12-21
- test: `tests/native_claude/test_mod.py::test_direct_claude_applies_native_subagent_target`
- kind: test bug
- PR: #2610

The older client passed the version and model assertions but the fixture
accepted any tool result as a completed parent turn. It could also count an
auxiliary request as child inference. Run the fixture in foreground mode with
a usable child tool and require the successful result for the specific Agent
call as well as the corresponding non-auxiliary model request.
