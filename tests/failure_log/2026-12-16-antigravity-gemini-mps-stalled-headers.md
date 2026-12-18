- date: 2026-12-16
- test: `tests/integration/test_ug_configure_antigravity.py::test_ug_configure_antigravity_gemini_mps`
- kind: caught regression
- PR: #2440

Run 49716669176 job 153150173145 (artifact `integration-full-antigravity-ubuntu-22.04`): on both attempts a Gemini `streamGenerateContent` request through the Antigravity proxy sent its body and never received upstream headers. Local request `9c1b2c860ebb` got 30 s of wait, the early 200 and 13 keepalives before agy's 240 s print timeout. The early-headers keepalives from #2000 had removed Antigravity's own 60 s header-timeout retry, so nothing recovered the stalled request. The proxy now sends one parallel upstream request after 90 s without headers and relays the first answer. Why the gateway request stalled is still unknown.
