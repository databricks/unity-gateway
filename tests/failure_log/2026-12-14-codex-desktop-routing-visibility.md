- date: 2026-12-14
- test: `tests/test_codex_desktop_routing.py::test_routed_desktop_spawn_exposes_selected_model_and_reason`
- kind: caught regression
- PR: #2231

Desktop routing suppressed the shared routing notice, so successful child work
gave users no visible model selection. The Desktop hook now emits the native
model/reason notice and prefixes successful routed assignments with a compact
Smart Router selection label for the created-agent instructions preview. Native
v1 assigns its own nickname; no unsupported naming argument is added. The full
original task follows unchanged and retains its original audit digest and length.
The regression fails on the prior implementation. Component checks cover hook
output; native Desktop rendering still requires Mac validation.

Superseded: Desktop now keeps successful routing silent; the selected model is visible in the native child.
