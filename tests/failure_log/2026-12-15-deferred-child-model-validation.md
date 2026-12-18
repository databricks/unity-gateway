- date: 2026-12-15
- test: `tests/test_codex_savings.py::test_deferred_nested_child_retains_native_model_validation`
- kind: caught regression
- PR: #2247

A child selected a cheaper model and completed its turn before its parent supplied
a routing receipt for the main model. Replay accepted routing before applying the
earlier settings, so it committed usage at the conflicting model. Repeating the
receipt left the false estimate visible. Both native receipt formats reproduced
$19.80 of savings on `7cb8709` where the estimate should have been unavailable.

Replay now keeps completed turns pending until the replayed model is validated
against the receipt. The existing nested-child test covers settings before the turn,
matching models with exact costs, and conflicting models that suppress both the
footer and usage report after repeated receipts.
