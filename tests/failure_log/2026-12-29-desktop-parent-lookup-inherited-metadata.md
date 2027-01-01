- date: 2026-12-29
- test: `tests/test_codex_desktop_evidence.py::test_thread_records_rejects_inherited_parent_metadata_in_a_child_fork`
- kind: test bug
- PR: #2683

Run 52549039564 timed out waiting for a logs command on the parent. Metadata-only
comparison identifies the selected diagnostic stream as the last child's fork:
its first session metadata identifies the child, while later copied history
contains the parent's session metadata. Matching any metadata entry selected the
wrong live transcript. The diagnostic tail had omitted the child's first entry.

Match only the rollout's own first session metadata, as other identity lookups do.
A real-file regression rejects an inherited-only parent match and selects the
actual parent when present, while preserving child lookup. It fails before the
fix. All native completion, exact logs, routing and settings assertions remain;
this does not establish that every remaining native logs failure is fixed.
