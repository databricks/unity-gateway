- date: 2026-12-04
- test: `tests/e2e_cuj/test_cuj9_model_sources.py::TestModelSources::test_sources_claude_discovers_mixed_models_and_uses_custom_default`
- kind: change detector
- PR: #2115

CUJ9 expected an Auto row under managed routing after the default preset changed
to blind subagent orchestration. Require the exact regular-model inventory with
no Auto row, retaining the completed task and paired inference assertions.
