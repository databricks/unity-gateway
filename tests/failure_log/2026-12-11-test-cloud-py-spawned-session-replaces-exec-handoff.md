- date: 2026-12-11
- test: `tests/test_cloud.py` interactive handoff tests
- kind: change detector
- PR: #2344

The interactive handoff now spawns the ssh session and waits instead of exec-ing into it, so the
resume/shell/delete hints can print locally (each on its own plain line) after the session ends —
including after an abnormal disconnect, which previously printed nothing. `with_exit_instructions`
(the remote printf) and its test are gone, the two exec-failure tests collapsed into
`test_spawn_failure_at_handoff_deletes_created_sandbox`, and the tests that asserted on
`fake.exec_argv` for launches now assert on the spawned `fake.session_argv`. The hint tests
assert the local print; the session's exit code is the launch's exit code.
