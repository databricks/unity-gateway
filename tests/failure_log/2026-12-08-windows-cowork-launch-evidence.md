- date: 2026-12-08
- test: Windows Cowork file task (Anthropic relay), CI run 48037709639
- kind: pending investigation
- PR: #2223

The file task failed before submitting a prompt: Claude opened no window and no
Claude process remained. The launcher discarded its process handle, so the
artifact could not distinguish an early exit from a process that stayed alive
without a window. The later skill and MCP tasks passed. Existing macOS startup
markers and Windows UI-control wait diagnostics do not cover this boundary.

Retain the native launch PID, observed exit state/code, timestamps and CI identity
in the existing result artifact before cleanup, for all Windows task capabilities
and inference/onboarding. Collect only fixed metadata; capture failure preserves
the original test result. Real-child self-checks cover exited, running and absent
processes and controlled-failure artifact serialization. Native Windows CI still
needs to exercise this telemetry; the underlying startup cause remains unresolved.
