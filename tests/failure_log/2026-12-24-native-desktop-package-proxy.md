- date: 2026-12-24
- test: `codex-routing-macos` in Integration run `51509179409`
- kind: pending investigation
- PR: [#2683](https://github.com/databricks/unity-gateway/pull/2683)

Hosted macOS could not connect to the internal PyPI proxy while building ug;
`uv-dynamic-versioning` fetch timed out after two retries. Zero test cases ran.
Native UI and usage attribution remain unverified. Recovery uses the repository's
existing approved JFrog OIDC pattern, with user-authorized OIDC permission restricted
to the two Desktop routing jobs. Reusable callers forward its permission ceiling;
other jobs keep read-only defaults. Component coverage checks credential scope,
approved destinations and cleanup. A fresh native run is still required.
