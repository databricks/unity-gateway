- date: 2026-12-03
- test: automatic inspection cutoff with continued child progress beyond ten minutes
- kind: caught regression
- PR: #2037

Stopping an inspection at its own budget also stopped child supervision, leaving
healthy children exposed to the old finite ceiling. Distinguish the supervisor's
own cutoff from caller cancellation so observed child progress still extends the
wait without another inspection.
