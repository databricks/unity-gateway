- date: 2026-12-15
- test: `tests/test_cloud.py::test_unidentifiable_local_ug_fails_with_guidance_before_any_sandbox`
- kind: change detector
- PR: #PENDING

Same cause as the failed-build test: under `auto` the unidentifiable-local error surfaces after the Sandbox exists (and is deleted). The test passes `--ug-version local` to keep asserting the refusal creates nothing; auto's own error is covered by `test_auto_fallback_when_the_local_ug_cannot_be_identified_fails_with_guidance`.
