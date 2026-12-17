- date: 2026-12-05
- test: macOS Cowork completed-task snapshot recovery
- kind: test bug
- PR: #2141

The macOS Accessibility helper can append a numeric AX error to its missing-window message,
but the VM-restart snapshot recovery accepted only the bare message. A controlled regression
confirmed that the annotated error failed despite otherwise satisfying the recovery guards;
a live occurrence of this exact combination has not been observed.

Recovery now recognizes exact window- and process-unavailable errors, with or without a numeric AX suffix.
Session completion, task identity, fresh VM-reinstall evidence and the one-recovery limit remain required.
