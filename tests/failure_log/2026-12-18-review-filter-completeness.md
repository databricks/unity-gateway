- date: 2026-12-18
- test: `tests/test_ug_review_bot.py::test_completeness_rejects_filter_failures`
- kind: provider response / adapter defect
- PR: follow-on to #2398

The OCR parser treated invalid filter output as an empty removal list. Its
reported complete result passed the workflow, which only warned about the
filter failure. Both parse-failure and request-failure cases fail against the
previous workflow because it exits successfully. The repaired completeness
step rejects those cases and blocks the recommendation while preserving valid
zero-removal results. The original empty response's cause is not established.
