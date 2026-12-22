- date: 2026-12-22
- test: `tests/integration/test_ug_codex_initial_prompt.py::test_codex_initial_prompt_keeps_policy_metadata_and_feedback_off`
- kind: test bug
- PR: #2651

The new journey failed on Linux and Windows before checking the user instruction:
it expected top-level smart_router instead of route_selector.config.smart_router.
Use the existing wire schema, retain the exact instruction and served-metadata
assertions, require zero route selections after off, and isolate startup validation
from configure requests. Add bare model-pin journeys alongside initial argv cases.
