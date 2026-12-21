- date: 2026-12-21
- test: `scripts/codex_provider_probe.py` (isolated fork experiment)
- kind: test bug
- PR: pending

The native Codex fixture stubbed the saved routing preference in a new home
without creating its parent directory, which normal configure creates. The
receipt store now creates missing parents when recording a verified call.
The fixture exercises real Codex with a synthetic routing decision.
