- date: 2026-12-15
- test: `tests/test_cloud.py::test_receipts_fall_back_to_the_hash_when_the_revision_is_missing`
- kind: test bug
- PR: #2433

The second invocation asserted `fake.child_commands == []`, but the FakeCloud accumulates across
invocations and the first (matching) one had already appended its launch command, so the
assertion could never hold. The test now records the length before the second invocation and
asserts it did not grow. Caught by this PR's own CI.
