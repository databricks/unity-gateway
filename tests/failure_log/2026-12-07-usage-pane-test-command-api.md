- date: 2026-12-07
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[savings.test.ts]`
- kind: test bug
- PR: #2198

The new pane-fallback cases called `$.ui.close` on the native test interface,
which does not expose that method. The plugin interface does. The cases now
exercise the next `/usage` command while the prior pane is open; the product
closes it before falling back to the built-in screen.
