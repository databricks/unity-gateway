- date: 2026-12-17
- test: `tests/test_cli.py::TestConfigureSharedState*`, `tests/test_claude_search_discovery.py::test_claude_only_setup_*`
- kind: change detector
- PR: #2498

The probe stubs pinned `probe_unity_gateway_capabilities`'s positional
signature (`lambda w, t` / `lambda *_`); passing the new `reauth_hint` keyword
made every stub raise `TypeError`. The stubs now accept `**_` — they stand in
for the probe, not for its signature.
