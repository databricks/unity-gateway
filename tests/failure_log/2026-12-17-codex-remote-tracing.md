- date: 2026-12-17
- test: `tests/test_codex_remote_savings.py::test_cli_remote_attachment_keeps_savings_opt_in`
- kind: caught regression
- PR: #2477

Tracing launches bypassed remote savings attachment. The tracing-enabled fresh
and resume cases failed because the adapter was never called. Both launch paths
now use the same attachment dispatch before running the terminal, preserving the
OTLP overlay and proxy cleanup. The cases pass with tracing on and off, including
savings disabled.
