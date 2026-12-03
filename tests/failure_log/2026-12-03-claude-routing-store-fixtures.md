- date: 2026-12-03
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding`
- kind: change detector
- PR: native Claude OFF resume fix

The native mod fixtures lacked store handlers outside Auto. Adding conversation-scoped
routing preferences made startup skip those incomplete fixtures and broke savings cases.
The fixtures now supply the native store contract in ordinary mode too; their existing
behavior assertions remain intact.
