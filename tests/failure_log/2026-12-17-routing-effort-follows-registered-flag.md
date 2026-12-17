- date: 2026-12-17
- test: `tests/test_routed_effort_wiring.py::test_routing_effort_follows_registered_flag`
- kind: change detector
- PR: #2510

The test pinned `ENABLE_SMART_ROUTING_EFFORT` alone accepting a Codex select's
effort level. Routed-effort acceptance now follows the session's revision
record: the flag no longer decides on its own, and a no-selector launch needs
its routing already on. The wiring file was deleted;
`tests/test_smart_routing_effort.py::test_routed_effort_acceptance_follows_the_revision_record`
covers capable revisions, `_v0` names and no-record launches for both agents,
and the transport-parse half (a parsed level dropped without an accept flag)
stays covered by `test_env_gate_off_drops_parsed_effort`. The env-flag
fixtures in `tests/test_smart_routing_effort.py` now select a capable revision
instead of exporting the flag.
