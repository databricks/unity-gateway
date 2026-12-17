- date: 2026-12-09
- test: `tests/test_gateway_proxy_security.py::test_accepts_node_fetch_mode_only_for_inference`
- kind: caught regression
- PR: #2259

Node's built-in fetch sends a lone Sec-Fetch-Mode: cors on legitimate inference requests.
The shared browser-header guard rejected it. Permit that one mode on inference handlers
while retaining rejection of all other Fetch Metadata, Origin, and Cookie headers.
OTLP retains its prior blanket rejection, including cors. Duplicate modes remain rejected.
