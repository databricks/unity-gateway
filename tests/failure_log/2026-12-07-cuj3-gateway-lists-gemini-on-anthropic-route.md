- date: 2026-12-07
- test: `tests/e2e_cuj/test_cuj3_models.py::TestCatalogDiscovery::test_catalog_discovery_copilot_registry_and_default_task`
- kind: test bug
- PR: #2207

[Main CI run 47920276229](https://github.com/databricks/unity-gateway/actions/runs/47920276229/job/146981401775)
failed CUJ 3 because Copilot's registry for `ug_e2e.models` held `gemini_flash` beside the four
expected services. Every CUJ 3 run from 20:43Z passed and every run from 21:11Z failed, on
main and on PR branches with different bases; no commit in between touched the Copilot or
catalog code. `ug copilot --model-location` registers the scoped Anthropic-route listing as the
gateway returns it, so the gateway started listing `gemini_flash` on that route. During the
rollout one run still saw the old listing in the Claude picker case and the new one three minutes
later in the Copilot case; from 21:45Z the Claude picker case failed too, right after configure.

Claude Code and Copilot use what the Anthropic route lists, by design, so the fixture now
expects `gemini_flash` there, and a Claude headless task on `gemini_flash` proves the gateway
serves it. Codex still excludes it. No product behavior changes.
