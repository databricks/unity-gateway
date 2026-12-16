- date: 2026-12-15
- test: `tests/test_skills_download.py::TestUpdateStaleSkills::test_updates_are_not_reported_as_usage`
- kind: caught regression
- PR: #2414

Refresh stopped handling legacy records without destination lists. The fallback now uses only the original skill roots.
