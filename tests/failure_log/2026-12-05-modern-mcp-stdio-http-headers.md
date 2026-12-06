- date: 2026-12-05
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_skill_calls_mcp`
- kind: caught regression
- PR: #2121

Harness run 47460445721, job 145484737179 installed the legacy negotiated-header fix
but the newest Desktop still received a missing MCP-Protocol-Version error during
startup. The bridge learned a version only from legacy initialize responses, while
modern requests carry their version in per-request wire metadata. A real SDK/stdio/HTTP
reproduction lost that header before server/discover reached the HTTP peer.
Mirror validated version/method/name fields at the existing HTTP client boundary for
both SDK majors; retain legacy negotiation, foreign metadata and gateway errors.
Real relay/backend/HTTP regressions cover modern discovery and named requests, including
safe encoding and changing versions. Latest Desktop validation remains outstanding.
