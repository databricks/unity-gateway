- date: 2026-12-28
- test: `tests/integration/test_ug_copilot_models.py::test_ug_copilot_one_setup_runs_models_offered_by_their_listing`
- kind: test bug
- PR: #2743

On Windows with Copilot CLI 1.0.106, Qwen was asked for a file "in the current directory" and opened
that name in the home folder instead, in both attempts, so Copilot denied the read. Grok and Amazon
Ergo opened the right path in the same run, and Qwen did on 1.0.91. The test now gives the full
path, as the GPT journeys do.
