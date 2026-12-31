- date: 2026-12-30
- test: `tests/test_model_tests_runner.py::test_a_working_model_passes_with_the_answering_model_unverified`
- kind: change detector
- PR: #2847

This and the other tests that run the stub harness against a harness with the test server failed because the new multi_turn check ran and the stub couldn't call next_clue. The stub now walks the clue chain the way a model would; no test changed.
