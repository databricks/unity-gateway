- date: 2026-12-07
- test: `tests/e2e_cuj/test_cuj3_models.py::TestCatalogDiscovery::test_catalog_discovery_claude_picker_preserves_default`
- kind: test bug
- PR: #2208

In [main CI run 47931706795](https://github.com/databricks/unity-gateway/actions/runs/47931706795),
the Claude picker retry failed with `FileExistsError` while initializing `Claude-3p`.
The class-scoped CUJ home survives individual test retries, but Desktop setup required
both its directories to be absent. This secondary error hid the original failure.
The concurrent catalog expectation mismatch was separately fixed by
[PR 2207](https://github.com/databricks/unity-gateway/pull/2207).

The shared helper now accepts existing directories, covering its CUJ1, CUJ2 and CUJ3
callers without changing retry counts, assertions or product behavior. Filesystem
regressions exercise fresh and repeated setup, retain unrelated profile bytes, verify
the seeded profile and CLI auth inputs, and still reject files occupying either
directory path. These offline checks do not establish live Desktop or gateway coverage.
