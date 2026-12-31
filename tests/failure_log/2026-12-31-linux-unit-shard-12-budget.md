- date: 2026-12-31
- test: `Unit tests · Linux · 12/24` in run `53005680917`
- kind: test bug
- PR: #2861

All 1,243 executed tests passed (six skipped) in both attempts, with two reruns each,
but the shard exceeded its doubled 110s run budget at 123.258s and 118.96s on #2860,
which touches none of its files. Main's own shard 12 (run `53006070685`) took 120.00s
with the same two reruns, so the shard carries about 60s of base work while the pooled
Linux calibration has p95 26s and max 32s. Linux shards share one budget, so every one
was raised from run 55s / total 60s to 65s / 70s; tests and shard assignment are
unchanged. Rebalancing shard 12's files is a possible follow-up.
