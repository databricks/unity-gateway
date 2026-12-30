- date: 2026-12-10
- test: `tests/test_codex_catalog.py::test_gemini_hosted_profiles`
- kind: caught regression
- PR: #2272

Gemini 4 Neon had no known hosted profile, so its catalog entry inherited the 32,768-token
fallback window and compacted early in a real Neon session. Gemini 4 Argon, Carbon, Hydrogen,
and Neon now have hosted profiles with a 1,048,576-token window; native metadata keeps precedence.
