- date: 2026-12-16
- test: `tests/test_ownership.py::TestDocsAreGenerated::test_docs_section_matches_tables`
- kind: caught regression
- PR: #2420

Regenerating the admin reference dropped the shared relay description. The Claude ownership table now supplies that description when generating the reference.
