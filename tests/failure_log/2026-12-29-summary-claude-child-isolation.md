- date: 2026-12-29
- test: `tests/test_claude_smart_routing_v2.py::TestV2Launch::test_progress_summary_opt_in_is_launch_scoped`
- kind: caught regression
- PR: #2784

A nested Claude launch inherited the parent revision's injected flag. A private launch marker now restores the prior user value for the nested launch.
