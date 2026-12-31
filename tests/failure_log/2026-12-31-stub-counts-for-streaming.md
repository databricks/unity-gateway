- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_a_working_model_passes_with_the_answering_model_unverified`
- kind: change detector
- PR: streaming check

This and six other tests that run the stub harness failed because the new streaming check ran and the stub answered "Canberra" to the counting task, so the pair became PARTIAL. The stub now replies with the numbers 1 to 300 to that task and reports Claude's `end_turn` stop reason; no test changed.
