- date: 2026-12-12
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[savings.test.ts]`
- kind: test bug
- PR: #2369

The `claude plugin test` subprocess for `savings.test.ts` (the largest mod test file,
2064 lines) needs ~24s of CPU locally and ~30s+ on loaded 4-core CI runners, so the
fixed 30s subprocess timeout sat inside the plausible runtime band. It failed twice at
30.01-30.06s on main CI run 48951659026 and again on PR #2368's branch. Timeout
diagnostics captured by #2368 (artifact `native-mod-timeouts-2.1.290-1`) showed the
native child CPU-bound for the whole window with an idle parent, ruling out a hang or
infrastructure failure. Fix: raise the native plugin validate/test command deadline to
120s for all three call sites, keeping hang detection inside the job's 10-minute
budget. No product change.
