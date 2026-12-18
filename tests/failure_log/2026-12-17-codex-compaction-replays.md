- date: 2026-12-17
- test: `tests/test_codex_savings.py::test_compaction_excludes_only_its_own_tokens`
- kind: caught regression
- PR: #2469

An excluded response was not recorded for deduplication, so a replay after compaction
could be priced or hide the estimate. A completed compaction-only turn also hid prior
savings. The adapter retains excluded response identities and recognizes a completed
turn with an observed compaction response without pricing that response.
