- date: 2026-12-15
- test: `tests/test_smart_router.py::test_explicit_reviewer_family_alias_is_priced_against_serving_model`
- kind: change detector
- PR: #0000

The test expected an explicitly named expensive reviewer to be denied. Explicit model choices now remain untouched, as required by the caller-choice contract. The test checks that both aliases are preserved.
