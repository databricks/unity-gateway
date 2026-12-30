- date: 2026-12-17
- test: native Claude feedback form at 56 columns
- kind: caught regression
- PR: #2484

Keeping the Auto turn-off form open across another task added a wrapped notice inside its original six-row body, hiding the input and Cancel button. Reserve room for the notice when opening the form and keep the prompt preview on one truncated line. The native component renderer does not reproduce terminal clipping; verify the displayed controls in the live terminal.
