- date: 2026-12-29
- test: `tests/test_claude_smart_routing_v2.py::test_inflight_mod_attempt_stops_legacy_reentry_but_not_unseen_spawns`
- kind: caught regression
- PR: #2782 (related; this follow-up is local-only)

A retained legacy hook routed a spawn while the native mod's Python hook was still fetching authentication. Record the mod attempt before reading controls or fetching authentication so the legacy hook skips the same call while still routing unseen calls.

2782-FU-legacy-reentry-unstarted: if the route-subagent-mod process never starts, no Python marker exists, and the legacy hook can't tell that apart from a spawn the mod never saw. The mod's own guard-timer deny still blocks that spawn on the native side, per UCoS Ruling 1291.
