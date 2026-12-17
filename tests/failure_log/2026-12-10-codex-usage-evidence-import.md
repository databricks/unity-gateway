- date: 2026-12-10
- test: `tests/test_cuj_evidence.py`
- kind: change detector
- PR: #2247

Moving the native usage reader to the shared CUJ helpers left this component test
importing its old private name. Import the shared reader and retain all existing
negative controls for stale, child-only, incomplete and fabricated reports.
