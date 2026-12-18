- date: 2026-12-18
- test: `tests/test_codex_catalog.py::test_generic_non_gpt_uses_conservative_ordinary_tool_defaults`
- kind: change detector
- PR: #2272

Unknown-model fallback metadata changed from `none`-only reasoning to `low`/`medium`/`high`
with `medium` as the default (while keeping pre-reasoning GPT-3/4 models at `none`-only).
Updated fallback assertions in `tests/test_codex_catalog.py` to expect `medium` and
`["low", "medium", "high"]`, and switched the mixed-destination no-shared-effort test case
from `eu/unknown-deployment` to `gemini-4-hydrogen`.
