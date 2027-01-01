- date: 2026-12-24
- test: `tests/test_codex_desktop_routing.py::test_hook_stages_preserve_routed_output_and_never_include_request_material`
- kind: pending investigation
- PR: #2683

Native controls completed, but a later child task had no routing decision. The
specific hook rejection remains unknown. Normal private diagnostics now record
fixed stages and reasons for existing managed-admission, payload, local-binding,
transcript, file-age, project, selection and final recheck exits.

Records contain only approved enums and existing success/error categories. They
never include IDs, paths, argv, environment, prompts, models or exception text.
Managed admission passes the same recorder into Desktop routing; stdin is not
parsed twice and the existing per-process budget is shared. Existing private
atomic storage, silent I/O handling, retention, count and byte limits are unchanged.

Guard and return behavior remain intact. Tests preserve routed payloads, failed
protection returns, off/explicit frozen state reads and no-auth behavior; they also
exercise fixed file categories in the original check order, post-selection
state/policy/settings/model/scope/budget refusals, proof loss, privacy and limits.
The separate empty-logs Unicode-copy failure is parent-owned; this diagnostic
change does not alter report encoding, routing logic or native acceptance assertions.
