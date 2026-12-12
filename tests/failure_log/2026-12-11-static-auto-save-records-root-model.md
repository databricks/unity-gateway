- date: 2026-12-11
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[savings.test.ts]` (saving a static Auto model away and back retains the intervening switch)
- kind: change detector
- PR: #2309

The orchestrator root record now fires on a static chooser save as well as a native
`Set model` confirmation, so the savings fixture's `process.run` mock saw a second
stdin-carrying run (`--record-root-model`) and parsed it as a usage write, clobbering
`state.usage` with `{"session_id": ...}` and losing the expected `main_model`. The
production call is intentional; the fixture already special-cased the sibling
`--record-route-validation` argv, so it now answers the root record the same way
instead of conflating it with the usage snapshot.
