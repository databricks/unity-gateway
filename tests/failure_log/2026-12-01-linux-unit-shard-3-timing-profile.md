- date: 2026-12-01
- test: Linux unit shard 3 timing profile
- kind: test bug
- PR: #1973

Jobs 142978052076 and 142987237910 passed all 3065 assertions but took 57.691s and 56.473s against the unchanged 55s run budget. The Codex v2 file still had a 0.01s/90-case profile although its complete 135-case JUnit measured 50.23s, including sixteen 3s lifecycle cases in one chunk. Reuse the existing #1986 measured profile for only this file, splitting its slow cases through the existing planner; retain 24 Linux/64 Windows unit shards, every case, and all budgets.
