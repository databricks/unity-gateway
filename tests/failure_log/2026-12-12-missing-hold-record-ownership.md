- date: 2026-12-12
- test: `tests/test_claude_prompt_handoff.py::test_first_prompt_hold_only_owns_its_held_prompt`
- kind: change detector
- PR: #2338

The hold-ownership tests pinned the old default that a live socket with no
record owns any prompt, which made prompts routed before a successful claim
(fallback, or a failed record publish) read as owned. Ownership now begins
only at the record's atomic replace, so `test_first_prompt_hold_only_owns_its_held_prompt`
and `test_hold_record_is_published_as_a_complete_digest_by_replace` were updated to
assert the unowned window, and `test_unroutable_first_prompt_is_allowed_and_unowned`
and the in-window assertion in `test_failed_hold_record_does_not_claim_the_turn`
cover the fallback and failed-publish paths.
