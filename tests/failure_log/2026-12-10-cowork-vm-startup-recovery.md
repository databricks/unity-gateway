- date: 2026-12-10
- test: macOS Cowork desktop tasks
- kind: third-party app defect
- PR: #2273

Desktop could complete host-side tasks while its VM was still starting, then quit during
native startup recovery and interrupt later checks. Gate functional work on current-launch
readiness and retry recognized native startup failures up to five attempts within the
existing startup budget. Preserve each failed attempt and fail on exhaustion, unsafe cleanup,
or unrelated errors. The underlying native timeout remains unresolved; repeated CI validation
is required to establish the mitigation's reliability.
