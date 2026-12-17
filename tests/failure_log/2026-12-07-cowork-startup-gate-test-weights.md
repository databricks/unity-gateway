- date: 2026-12-07
- test: `Unit test times`
- kind: test bug
- PR: #2173

The startup-gate component cases increased the macOS harness collection by 18,
which tripped the stale-weight check on Linux and Windows. After merging current
main, local collection confirms 398 cases. Update both recorded counts while
preserving main's measured timings; the next full CI run records fresh timings.
