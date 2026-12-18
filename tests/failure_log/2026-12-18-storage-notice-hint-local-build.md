- date: 2026-12-18
- test: `tests/test_cloud.py::test_storage_notice_hint_selects_the_same_target`
- kind: test bug
- PR: #2489

PR #2489 introduced a test that selected auto with an old fake image, causing a local ug build or editable source lookup on CI. The fake image now reports a supported probe protocol, so the test exercises the notice without depending on the runner's installation.
