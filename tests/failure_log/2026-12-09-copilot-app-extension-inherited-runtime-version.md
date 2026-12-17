- date: 2026-12-09
- test: `tests/copilot_app_extension.test.mjs` (default-mode and unknown-runtime tests)
- kind: test bug
- PR: #2255

The child extension inherited COPILOT_CLI_BINARY_VERSION from a Copilot CLI session running the
suite, so it took the 1.0.119+ sync path and four options-mode tests failed. `setup` now drops the
variable from the child's environment.
