- date: 2026-12-16
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2420

The relay lifecycle entry used a full PR URL. Its PR field now uses the number format the validator requires.
