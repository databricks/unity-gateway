- date: 2026-12-15
- test: `tests/test_skills_download.py::TestUpdateStaleSkills::test_deadline_mid_fetch_writes_only_bundles_that_arrived`
- kind: caught regression
- PR: #2414

Refresh stopped handling legacy records without destination lists. The fallback now uses only the original skill roots.
