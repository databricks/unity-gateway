- date: 2026-12-15
- test: `tests/test_codex_savings.py::test_unattributed_metadata_does_not_hide_completed_savings`
- kind: caught regression
- PR: #2247

Non-spawn activity and collaboration items from an untracked thread accumulated in
the deferred queue even though accounting ignored them. Exhausting the queue marked
existing sessions incomplete and hid valid footer/report totals. Both added event
variants failed with both native receipt formats before the fix. The collector now
discards these items before queueing, retaining spawn, model and compaction metadata.
The same cases still require unattributed usage to suppress incomplete estimates.
These component checks use controlled native events, not live model calls.
