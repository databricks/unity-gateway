- date: 2026-12-22
- test: Codex Desktop inference on macOS and Windows
- kind: test bug
- PR: #2617

Both jobs passed their routing assertions but then failed model separation because the CLI smart-routing fixture sent Desktop traffic to the CLI lane's model pool. The Desktop fixture enables routing with the model reserved for Desktop. Both jobs still require the gateway decision, the child completing on its selected model, and the parent completing on its configured model.
