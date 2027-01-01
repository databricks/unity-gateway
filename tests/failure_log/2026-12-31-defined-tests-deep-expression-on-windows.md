- date: 2026-12-31
- test: `tests/test_integration_contract.py::test_defined_tests_counts_functions_methods_and_literal_parametrize_cases`
- kind: test bug
- PR: #2859

On Windows, parsing the test's 3,000-term expression raised `RecursionError` during AST construction. That platform's parser can't nest as deep, and its recursion budget also depends on the caller's stack, so the planning step and pytest's hook could disagree on such a file. `defined_tests` now parses on a fresh thread and counts a source too deep to parse as no tests. The test now uses 9,500 terms and expects one test where a fresh thread can parse the source and none where it can't, and it counts from a stack that goes through builtins. Both fixes are in test code: the planner lives in `tests/`.
