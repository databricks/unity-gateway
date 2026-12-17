- date: 2026-12-05
- test: `tests/test_codex_savings.py::test_footer_write_failure_recovers_without_losing_valid_usage[v2]`
- kind: test bug
- PR: #2152

Run 47545486363, job 145753130117 failed with PermissionError 13 reading `launch/env.savings.json` while the collector was replacing the footer. The read-only polling helper did not tolerate a transient sharing denial.
Retry that error within the existing four-second deadline and re-raise persistent denial; malformed JSON still fails immediately. The fresh-session thread/value assertion now reads one polled snapshot rather than an unguarded second file read.
Regressions cover transient recovery, bounded persistent errors and malformed data. Both collaboration modes pass; product accounting, expected values and budgets are unchanged.
