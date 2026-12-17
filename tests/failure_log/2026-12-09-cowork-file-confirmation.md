- date: 2026-12-09
- test: macOS Cowork Hosted GPT file-read capability
- kind: pending investigation
- PR: #2263

In CI run 48388079645, the model requested confirmation before reading the selected
synthetic input file, despite the existing instruction not to ask clarifying questions.
The shared fixture now explicitly states the user authorized that read and asks for no
permission or confirmation. File-read, selected-folder, expected-model and completed-answer
checks remain required; the harness does not answer the question or resubmit the task.
This prompt mitigation has not been shown to prevent every future confirmation request.
