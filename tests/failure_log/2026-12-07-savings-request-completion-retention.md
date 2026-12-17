- date: 2026-12-07
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[savings.test.ts]`
- kind: caught regression
- PR: #2206

Completed responses can finish asynchronous accounting in a different order from
their completion timestamps. Evicting by insertion order discarded a newer request
while retaining an older one. Sort by completion time before retaining the latest
200 responses, including restored history. The existing retention/resume/clear case
now includes out-of-order timestamps; it failed before the fix and passes on
Claude 2.1.290 and 2.1.337.
