- date: 2026-12-13
- test: macOS Cowork Hosted GPT file-read capability
- kind: pending investigation
- PR: #2382

In run 49097179213, the model asked which selected folder to use and the unattended
file task waited for an answer until its deadline. The fixture now names the exact
selected file path on both platforms without exposing its random contents. Existing
file-read and completion checks remain unchanged. This removes the observed ambiguity,
but does not establish that a model will never ask another question.
