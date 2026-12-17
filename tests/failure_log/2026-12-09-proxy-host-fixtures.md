- date: 2026-12-09
- test: `tests/test_gateway_proxy.py::TestEarlyStreamHeaders`
- kind: change detector
- PR: #2259

The early-stream fixture supplied an unrelated Host header, which the shared local-client
validation now correctly rejects. Supply the actual listener authority while preserving
all timing and streaming assertions. Handler-level fixtures likewise provide local Host
and server context. The security boundary intentionally requires the listener authority.
