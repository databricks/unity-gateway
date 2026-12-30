- date: 2026-12-22
- test: `tests/e2e_cuj/test_cuj3_models.py::TestCatalogDiscovery::test_catalog_discovery_codex_picker_preserves_default`
- kind: test bug
- PR: #2644

[Main CI run 51008767258](https://github.com/databricks/unity-gateway/actions/runs/51008767258/job/157479834492)
failed CUJ 3 because the scoped Codex-route listing for `ug_e2e.models` returned `gemini_flash`
beside GPT Luna and Kimi. Four runs in the 08:00–11:00Z window failed with the same extra item
(one main CI run, three scheduled flaky-lane runs), all on main SHA `dec3b183`, and the PR-2644
attempt also failed on its own head; no commit in between touched catalog code. The
`codex-parent-catalog-mismatch.json` diagnostic from run 51012551306 captured the failing
request (X-Request-Id `5e146b93-9ee0-4028-a8b0-3e99d7317da4`, 09:07:41Z).

This extends the 2026-12-07 rollout that added `gemini_flash` to the Anthropic route: the
gateway now lists it on the Codex route too, and the fixture pinned the old inventory. The
expectation now accepts `gemini_flash` in the Codex catalog and picker, and the picker still
rejects the decoy schemas. Dismissing the picker must still complete the task on GPT Luna.
