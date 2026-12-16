- date: 2026-12-16
- test: `tests/test_managed_claude_relay.py`
- kind: test bug
- PR: https://github.com/databricks/unity-gateway/pull/2420

Initial component checks used the fixed production port despite selecting a scratch port, then treated TCP TIME_WAIT as a live listener. Resolve the internal default at invocation time and check rebinding with the listener's POSIX reuse policy. Requests still require real streamed responses before and after launcher exit, and final release still requires a bindable port and removed metadata. The failed-bind test supplies a synthetic Databricks bearer like the wrapper tests so it reaches binding rather than unrelated authentication setup.
