- date: 2026-12-03
- test: `tests/test_cowork_routing.py::test_config_uses_profile_models_without_persisting_auth`, `tests/test_cowork_routing.py::test_generated_custom_profile_keeps_cowork_claude_routes`
- kind: change detector
- PR: #2066

Both tests asserted Cowork Smart Routing's Claude-only candidate filter, which
this PR removes: routing now offers every model in the Desktop profile, matching
CLI smart routing, since #1958 and #2051 made non-Claude models natively
executable in Desktop. The expected `config["models"]` lists now include the GLM
and custom-GPT aliases, and the renamed
`test_generated_custom_profile_routes_all_profile_models` expects a GPT pick to
route and display. Assertions still cover dedupe, label/display handling,
header filtering, and the exact route options sent to the router, plus a new
test that a non-Claude-only profile configures and routes successfully.
