- date: 2026-12-15
- test: `tests/test_skills_download.py::TestUpdateStaleSkills::test_skips_second_rename_onto_the_same_new_name`
- kind: caught regression
- PR: #2414

Refresh stopped handling legacy records without destination lists. The fallback now uses only the original skill roots.
