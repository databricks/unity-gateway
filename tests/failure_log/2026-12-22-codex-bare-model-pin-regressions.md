- date: 2026-12-22
- test: `tests/test_codex_config.py::TestIsCodexInteractiveLaunch` and `tests/test_codex_smart_routing_v2.py::test_initial_prompt_retains_interposer_and_native_options`
- kind: caught regression
- PR: #2651

Attached -mMODEL became an explicit model but was still treated as consuming a
following token, rejecting bare TUI launches and accepting following exec/review
commands. Consume a separate value only for -m and --model. Bare -c model pins also
used the caller's model in Codex but exported the startup default to orchestration;
resolve that export for every pinned launch. Four focused assertions fail before
these fixes and pass after them. Hold hook routing and rate waits remain enabled.
