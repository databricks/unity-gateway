- date: 2026-12-05
- test: `scripts/cowork-inference/test-task.ps1 -Capability routing`
- kind: test bug
- PR: #2137

Run 47529627959, job 145703771379 rejected a completed routed child with
`Child transcript differs from resolved model`. Artifact
`cowork-inference-databricks/routing-on/session.jsonl` records the completed
receipt for agent `a47014c6f102ecb3f`, selected through UG's GLM service alias.
The child's backend response name differed from that service ID.

Use UG's own routing record instead: `requested_model` must equal `selected_model`,
as in the CLI hook integration tests, and completed native receipts must resolve
to the selection. All explicit tasks, routing parents and routed children use the
same case-insensitive base-model keyword and catalog-variant guard, without
per-model constants, special cases or deployment-suffix removal. Dated and
provider-prefixed Claude names follow that generic rule too. Longer matching model
IDs distinguish variants; missing or unreadable inventory fails clearly. Regressions
cover UG records, Claude/GLM/Kimi family checks, cross-family/fallback rejection,
profile loading and unavailable catalogs. Completion, assignment,
tool-result and API-error checks remain in place.
This intentionally changes the test contract, not product routing or inference.
