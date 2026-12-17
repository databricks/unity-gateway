- date: 2026-12-09
- test: `tests/test_cli.py::test_state_write_mock_does_not_leak_to_cowork_controls`
- kind: test bug
- PR: #2261

In the Scheduled Flaky Test Runs unit lane (run 48373120279, "Flaky unit tests · Linux") the
test started its own pytest with a copy of `os.environ`, which still held `UG_QUARANTINE_ONLY`;
the plugin's inverted mode deselected the nested run's own targets ("2 deselected", exit 5)
and the assertion on the nested exit code failed, so the quarantined test could never recover.
`tests/quarantine.py` now claims `UG_QUARANTINE_ONLY` for exactly the lane's session (popping
it from `os.environ` and handing the decision to its xdist workers through `workerinput`), so
nested pytest processes keep the default skip policy.
