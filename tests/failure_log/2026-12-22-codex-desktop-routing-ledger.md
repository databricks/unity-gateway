- date: 2026-12-22
- test: Codex Desktop inference on macOS and Windows
- kind: test bug
- PR: #2617

Both jobs passed their routing assertions but then failed model separation because the CLI smart-routing fixture sent Desktop traffic to the CLI lane's model pool. The Desktop pool's GPT-5.6 Sol emitted an encrypted spawn that UG correctly skipped. Run each routed GUI journey in its own smart-model lane after the CLI smart jobs release that pool. Both GUI lanes require a real router decision and a completed child on the selected model.
