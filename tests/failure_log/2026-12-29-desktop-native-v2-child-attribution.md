- date: 2026-12-29
- test: `tests/test_codex_desktop_controls.py::test_owned_thread_requests_enable_named_native_children_without_changing_settings`
- kind: caught regression
- PR: #2683

Historical native attempts completed routed children but their usage labels were
empty. Approved field-presence projections showed six calls without task_name.
Official pinned Codex source confirms V1 omits that field and creates no agent
path; V2 requires it. The existing exposure override did not enable the V2 backend.

Accepted adapter-owned thread start/resume/fork requests now add the supported
features.multi_agent_v2.enabled=true override alongside the existing exposure
setting. It remains enabled while routing is off so explicitly requested children
can receive off attribution. No argument translation, model/role/instruction or
permission override, saved-file write, shared metadata or schema change is added.

Six regressions failed before the one-line source repair. Component checks cover
all three request types with routing on/off, unchanged caller-owned requests,
native settings bytes/mtime, parent model, permissions and unrelated overrides.
Pinned V2 defaults to full-history fork_turns=all rather than V1 fork_context=false;
native UI fork behavior and correlated on/off/on-again child usage still require
the next acceptance run. No live repair success is claimed by these checks.
