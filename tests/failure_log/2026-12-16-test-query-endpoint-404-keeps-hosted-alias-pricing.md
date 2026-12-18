- date: 2026-12-16
- test: `tests/test_codex_savings.py::test_query_endpoint_404_keeps_hosted_alias_pricing`
- kind: change detector
- PR: #2506

The live endpoint-rates API carries each hosted model only under the
alias-stripped spelling (`system.ai.claude-opus-5-5` answers;
`system.ai.databricks-claude-opus-5-5` returns no entry). While the query
endpoint's server-side flag is off, the refresh's `batchGet` GET requests both
the destination spelling and the alias-stripped one, so the test asserts both
spellings in the fallback URL, matching the live API, with the custom service
still priced through its destination.
