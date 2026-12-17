- date: 2026-12-07
- test: `tests/native_claude/test_mod.py::test_savings_mod_resolves_the_starting_alias`
- kind: change detector
- PR: #2198

The full snapshot equality rejected the request log's new `requests` and
`request_history_complete` fields on Claude 2.1.290 and 2.1.325. The test now checks
each existing initial-accounting invariant and the empty, complete request history
while allowing additive metadata. Model-alias and session-identity checks remain.
