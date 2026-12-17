- date: 2026-12-07
- test: `tests/test_integration_contract.py::test_cowork_ci_permissions_and_required_gate`
- kind: change detector
- PR: #2193

The test pinned `continue-on-error:` absent from the whole Cowork job body, so wiring
quarantined Cowork checks to `continue-on-error: ${{ steps.quarantine.outputs.* }}` on
their assert steps failed it. The pin was about the lanes staying required, not about
step-level softening, so the assertion now requires that the job itself is never softened
and that every step-level `continue-on-error` comes from the quarantine flags. The new
`test_cowork_lanes_quarantine_only_their_assert_steps` pins that only assert steps carry
those flags.
