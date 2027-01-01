- date: 2026-12-24
- test: `tests/test_codex_adapter_diagnostics.py::test_default_sink_never_writes_transport_streams`
- kind: caught regression
- PR: #2683

The default diagnostic sink wrote to stderr. Pinned Desktop source forwards every
stderr chunk to transport.onerror, so even valid metadata had a transport side
effect. The regression reproduced that output before the fix. Default records now
use bounded private per-process files and atomic replacement; filesystem failures
stay silent. Injected streams and the frozen record schema remain unchanged.
Component checks do not establish native baseline or command acceptance.
