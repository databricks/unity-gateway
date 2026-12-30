- date: 2026-12-28
- test: `tests/integration/test_ug_copilot_plugin_isolation.py::test_ug_copilot_session_ignores_the_app_plugin`
- kind: caught regression
- PR: #2743

On Copilot CLI 1.0.106 the task ended with "No GitHub OAuth token or Copilot HMAC key provided".
With experimental features on, the CLI starts the app plugin's extension, which took the session
for the desktop app's and replaced its models, so the turn fell back to a GitHub model. The
extension read `COPILOT_EXTENSION_SANDBOXED` being set as proof of the app, but from 1.0.106 the
CLI sets it too ("0" outside the sandbox). The extension now knows the app by the client id the
app gives its runtime or by the SDK path in the app's install, and otherwise looks for the app
among its ancestor processes. The app's sessions still don't wait for a process listing.

Outside the app the extension also exits now. The CLI waited 30 s at startup for it to join, on
earlier versions too, because the runtime keeps an extension's process alive.
