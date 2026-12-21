- date: 2026-12-02
- test: `smart-router-debug.test.ts` installed skill startup
- kind: caught regression
- PR: #1982

The real terminal rejected native command registration when the user's Smart Router skill already supplied the command, showing a startup hook error. Debug now reuses that command and updates only writable menu fields, preserving its native scheduling mode. The native cases cover startup with and without the skill and verify that debug help remains visible; the installed-skill cases failed before the fixes.
