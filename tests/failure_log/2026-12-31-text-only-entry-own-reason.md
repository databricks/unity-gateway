- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_every_text_only_model_cites_its_documentation`
- kind: change detector
- PR: #2853

A system.ai entry could hold only `model` and `source`. Entries can now give their own `reason` (grok-4-6 reads images, but the gateway refuses one in a tool result for it), so the test allows that key and checks its wording.
