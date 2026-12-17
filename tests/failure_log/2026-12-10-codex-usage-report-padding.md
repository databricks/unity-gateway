- date: 2026-12-10
- test: `tests/e2e_cuj/test_cuj7_model_discovery.py::TestUnmanagedModelDiscovery::test_ug_codex_custom_main_smart_router_usage`
- kind: test bug
- PR: #2247

Native Codex preserved all report values and layout but trimmed one trailing space
from wrapped table rows. The evidence helper compared invisible line-end padding
byte for byte and rejected both completed live runs. Compare lines after trimming
their trailing whitespace; retain exact values, wording, fences, line breaks and
column indentation. Component cases reject changed amounts and visible layout
and still require a new completed answer before accepting a report.
