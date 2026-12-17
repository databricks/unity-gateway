- date: 2026-12-07
- test: `tests/test_macos_cowork_harness.py::test_toggle_logs_validate_readable_model_labels`
- kind: change detector
- PR: #2109

The macOS Cowork routing-on job in run 47844457043 rejected completed local detail
output because its assertion still expected the encoded selected-model ID after logs
correctly switched to the recorded readable label. The assertion now checks that label,
with decoded-ID fallback for older records. Regression cases retain command-locality and
visible-output checks, reject missing or wrong labels, and cover both native transcript
formats. Native routing and child model identity assertions remain separate and unchanged.
