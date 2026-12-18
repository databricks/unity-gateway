- date: 2026-12-02
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #1982

The pending-checkpoint entry used a full PR URL instead of the required number, failing the log contract on Linux and Windows. Corrected that metadata; product code and the contract test are unchanged.
