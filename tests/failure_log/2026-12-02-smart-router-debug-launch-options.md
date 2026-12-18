- date: 2026-12-02
- test: `tests/native_claude/test_mod.py::test_native_options_are_launch_local`
- kind: change detector
- PR: #1982

The exact option-map assertion omitted the newly packaged diagnostic guide on Claude
2.1.290 and 2.1.325. Include its declared default while retaining the complete
comparison of each session's launch settings. Guide packaging has separate coverage.
