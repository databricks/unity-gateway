- date: 2026-12-07
- test: `tests/test_integration_contract.py::test_macos_cowork_matrix_keeps_inference_before_each_isolated_capability`
- kind: change detector
- PR: #2105

Rebasing onto the per-source macOS workflow exposed an expectation for the removed
direct Anthropic source. The matrix lookup raised `IndexError` after that source
was removed. Update the expected sources while retaining every remaining source's
capability, inference-prerequisite, and timeout checks. Direct Anthropic coverage
remains on the protected Windows staging runner.
