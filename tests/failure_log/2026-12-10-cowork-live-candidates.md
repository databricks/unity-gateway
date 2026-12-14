- date: 2026-12-10
- test: `tests/test_cowork_routing.py::test_hook_refreshes_profile_candidates_without_regenerating_plugin`
- kind: caught regression
- PR: #2290

Editing the Desktop profile left routing with candidates captured when the plugin was generated.
The regression failed on main because a newly added model was not offered to the router.
Hooks now reuse profile-field extraction against the current profile, while session controls
keep their original identity. Status also reads the current verdict so a cached rejection for
the old candidates cannot undo a successful on after a profile edit. Tests cover both paths,
candidate/header removal, empty profiles and explicit off without regenerating the plugin.
The status-after-enable test guards a regression introduced during implementation; it
does not reproduce the original defect on main.
