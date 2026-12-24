- date: 2026-12-24
- test: `tests/test_codex_adapter_diagnostics.py::test_preflight_bridge_records_fixed_reason_without_forwarding_or_mutation`
- kind: pending investigation
- PR: #2683

Pinned Desktop private adapter records show two ValueError failures after thread/start,
before native tool injection. Error category alone cannot identify the failed guard.
The native command journey remains blocked; this change does not establish its cause
or a native UI pass.

Existing guard failures now carry fixed reason codes while retaining their ValueError
semantics, original messages and refusal decisions. Settings mismatches record only
approved changed root-setting labels, mapping unknown keys to other. Exception text,
configuration values, paths, prompts and IDs stay out of diagnostic records. The
existing private-file sink, process budget, byte limit and retention are unchanged.

Component regressions exercise actual preflight refusals over pipes, strict thread
and source binding, workspace and settings checks, attribution conflicts, provider
and override checks, unknown errors and privacy. Initial new thread-validator tests
incorrectly assumed tmp_path was empty despite the existing .ucode fixture. Their
no-mutation assertion now targets a separate controls path.
