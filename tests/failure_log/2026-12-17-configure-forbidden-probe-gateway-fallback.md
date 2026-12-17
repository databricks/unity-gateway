- date: 2026-12-17
- test: `tests/test_cli.py::TestConfigureSharedStateUsePat::test_local_gateway_probe_failures_do_not_print_success[model-service-forbidden]`
- kind: change detector
- PR: pending

The probe now asks Unity Gateway's `/ai-gateway/v1/models` after the UC model-services
listing is refused with HTTP 403, so a token limited to the `ai-gateway` OAuth scope can
configure. The test fed exactly one fake response, so the extra request exhausted it. The
forbidden case now also supplies the gateway listing's response, which refuses too, so the
test still checks that configure fails with the UC error and never prints success.
