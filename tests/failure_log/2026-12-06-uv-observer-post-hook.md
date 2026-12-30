- date: 2026-12-06
- test: `Integration / Anthropic MPS staging (Claude, Linux)`
- kind: test bug
- PR: #2167

PR run 47627821312, job 146014441614, passed all 11 tests and recorded the
manifest lifecycle, then failed in setup-uv's post-job cleanup with
`Cannot find module 'null'`. Composite step outputs are unavailable when GitHub
reevaluates the nested action's environment for its post hook. Only attach the
observer preload when the path output exists; cleanup does not fetch a manifest.
Keep the original NODE_OPTIONS in both phases. Local HTTP and setup contracts
cover the observer; the composite post-hook lifecycle requires native CI.
