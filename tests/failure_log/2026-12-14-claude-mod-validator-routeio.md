- date: 2026-12-14
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding` (Claude Code 2.1.290); E2E CUJ 4 smart routing for Claude
- kind: caught regression
- PR: #2390

The stream router passed the runtime `$` into `routeIo`, imported from
subagent-routing.ts. Claude Code 2.1.290's mod validator rejects `$` crossing an
import, so the plugin failed validation and Claude launches lost subagent routing.
The stream path wires its io inline again; `routeIo` stays for the tool.call path,
which declares it in the same file.
