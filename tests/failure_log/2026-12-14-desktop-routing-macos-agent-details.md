- date: 2026-12-14
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_completes_a_gateway_turn`
- kind: test bug
- PR: #2231

The routed child completed, but Desktop kept its agent details collapsed. The journey first waited
without expanding any card, then waited only for `Created an agent`; a later run rendered the same
activity as a dynamic `Worked for …` card. It now expands whichever visible agent-activity card
Desktop renders before reading the routed assignment preview.

Historical: the current journey validates native transcripts; expanded-card rendering is not verified.
