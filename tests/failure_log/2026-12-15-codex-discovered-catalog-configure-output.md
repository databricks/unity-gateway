- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_configure_reports_metadata_only_for_managed_lists_and_one_needed_restart`
- kind: caught regression
- PR: #2231

Automatic hosted discovery reused managed-model fallback warnings and intermediate
catalog publication could emit redundant restart advice. Discovery now keeps fallback
metadata without managed warnings; explicit managed GPT warnings remain. GPT OSS is
not reported as missing native GPT metadata. Configure publishes one final Desktop
reference and prints short restart advice only when that catalog/reference changes.
