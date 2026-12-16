- date: 2026-12-16
- test: `tests/test_smart_router.py::test_reviewer_is_not_pinned_to_owner_model`
- kind: change detector
- PR: pending (arnav-singhvi/fix-owner-pin-bypass)

The test asserted that a reviewer owner spawn on a delegating turn is routed again instead of
reusing the prompt-time pick. UG's own delegate instruction spawns code-review owners as
reviewers, so the product now pins every owner spawn of the routed task. The case is replaced by
`test_every_owner_spawn_reuses_the_prompt_pick`.
