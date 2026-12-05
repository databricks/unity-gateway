- date: 2026-12-05
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_skill_calls_mcp`
- kind: caught regression
- PR: #2120

The harness-latest Desktop job in run 47450358836 used MCP SDK 2.3.0. Native
logs recorded startup rejection because MCP-Protocol-Version was missing. With
its search tool unavailable, the agent requested filesystem permission for a
manual proxy invocation; the test correctly rejected that unrelated approval.

SDK 2.x expects the session layer to stamp the negotiated version on HTTP
messages; the raw stdio bridge has no SDK ClientSession. The bridge now records
validated initialize results and forwards their version as transport metadata.
A regression runs the real bridge and SDK HTTP transport against MockTransport,
checks the server-negotiated header and preserved metadata, and verifies missing
or invalid versions do not become headers, including numeric values accepted by
SDK 1.x and Unicode digits that cannot form an ASCII HTTP header. The regression failed before the fix
and passed with SDK 2.1.1 and the failure's exact SDK 2.3.0. The real HTTP
negotiation check also passed with SDK 1.28.0 (the supported minimum) and 1.30.0;
malformed-result controls exercise the bridge separately from the SDK transport.
Shared stdio registration and the backend use this bridge for every supported
agent on both desktop platforms and Linux. Native OAuth HTTP registrations
bypass this bridge. Native Desktop remains unverified locally.
