- date: 2026-12-16
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_routes_default_v2_children`
- kind: caught regression
- PR: #2231

The pinned Desktop engine delegated an encrypted assignment and the child inherited the parent model. The router recorded zero decisions. User opt-in now supplies the native code-mode setting the bundled engine reads. The live test requests a fresh plaintext assignment and matches the native v2 start to a decision and a child file read on the selected model.

The first live rerun delivered the plaintext assignment and completed the file read, but the singleton GPT fixture produced no decision. The routing scenario now offers GPT and GLM and checks that both reached the router.
