- date: 2026-12-17
- test: `tests/test_claude_smart_routing_v2.py::test_custom_twenty_model_menu_keeps_preselector_filtered_rows`
- kind: change detector
- PR: #0000

The test compared the whole route response, which now also includes the explanation receipt fields. The pre-selector filtering it checks is unchanged; both parameterizations (False, True) now expect the added fields.
