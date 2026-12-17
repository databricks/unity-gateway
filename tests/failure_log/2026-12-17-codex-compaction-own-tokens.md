- date: 2026-12-17
- test: `tests/test_codex_savings.py::test_unknown_compaction_or_reroute_model_hides_estimate[item/started]`
- kind: change detector
- PR: pending

A `contextCompaction` item used to set `incomplete_usage` for the whole session, which
`savings._price_usage` treats as unpriceable, so one compaction permanently hid the session's
estimate, including turns before it. The product change keeps the estimate and skips only the
responses that arrive between the compaction item's start and completion, because their request
model is not identified. The `[item/started]` case of the test pinned the old poisoning and
failed on the correct change; the fix was in the test — the parametrize now covers only
`model/rerouted` (which still hides the estimate), and
`test_compaction_excludes_only_its_own_tokens` covers the new compaction behavior.
