- date: 2026-12-17
- test: `tests/test_databricks.py::TestProbeUnityGatewayCapabilities::test_model_service_forbidden_reports_permission_error`
- kind: change detector
- PR: pending

The probe now asks Unity Gateway's `/ai-gateway/v1/models` after the UC model-services
listing is refused with HTTP 403, so a token limited to the `ai-gateway` OAuth scope can
configure. The test pinned the exact request list made on a 403 (only the UC listing). It now
checks that the UC listing is requested once and that nothing outside the UC and gateway
listings is called, without pinning their order. The fake also refuses the gateway listing, so
the test still checks that the UC failure is reported unchanged.
