- date: 2026-12-16
- test: `tests/test_smart_router.py::test_reviewer_is_not_pinned_to_owner_model`
- kind: change detector
- PR: #2461

The test asserted that a reviewer owner spawn on a delegating turn is routed again instead of
reusing the prompt-time pick. UG's own delegate instruction spawns code-review owners as
reviewers, so the product now pins every owner spawn of the routed task. A reviewer reuses only
a prompt-time pick: a pick a worker recorded at spawn time carries the task digest, and a
reviewer of that work still routes afresh. The case is replaced by
`test_every_owner_spawn_reuses_the_prompt_pick` and `test_reviewer_pins_only_to_a_prompt_time_pick`.
