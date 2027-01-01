- date: 2026-12-24
- test: `tests/test_codex_desktop_routing.py::test_binding_value_guard_details_preserve_decline_and_hide_all_private_material`
- kind: pending investigation
- PR: #2683

Approved native records establish a ValueError at Desktop binding preflight,
before selection, while status/logs/on/status succeed. Existing invalid_binding
metadata cannot identify which private-path, thread, control, proof, cwd or digest
guard failed. No behavioral defect or exact native rejecting guard is established.

Normal V4 diagnostics add only fixed binding_reason and optional binding_target
labels. Existing own ValueErrors retain their messages and ValueError inheritance;
existing control errors map to known labels. Narrow read/JSON/configuration/control
observation contexts preserve external exception types and re-raise them unchanged.
Unknown failures report other. No paths, IDs, values, permissions, owners, prompts,
models, exception text or credentials are recorded.

All guard decisions, proof fields, validation, state reads and authentication remain
unchanged. Tests exercise actual refusals and privacy across the frozen labels,
retain original assertions, and preserve the private sink and existing limits.
The next native records must establish the exact guard; this change makes no
baseline or inference acceptance claim.
