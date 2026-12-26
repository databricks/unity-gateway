- date: 2026-12-26
- test: `tests/test_cowork_session_evidence.py::test_completed_delegated_tool_evidence_is_scoped_to_the_native_child`
- kind: test bug
- PR: #2702

Main CI run https://github.com/databricks/unity-gateway/actions/runs/51908276486,
attempt 1, failed the macOS Databricks Hosted GPT Cowork file assertion on
`a84ddedb943db8b335f75763a54aafcdd193fff7`. The parent returned the exact file value,
and its completed native delegation receipt identified a child whose correlated
Read call successfully returned that value. The verifier searched only the parent
transcript, so it incorrectly reported no successful Read.

The shared verifier now accepts actual child tool-call/result pairs only for a
successful parent Agent/Task call with a completed native receipt and matching
child identity in that parent's subagent directory. Parent model, final answer,
exact file, contents and work-completion checks remain. Failed/missing child proof,
wrong identities, tool errors and cross-transcript result pairing still fail.
macOS and Windows retain the child evidence through their existing redactors.
File and skill paths share the fix; MCP and routing retain their separate contracts.

The retained incident fails on the original verifier and passes with the fix.
Filesystem-backed component regressions cover both platform path formats and
negative controls without monkeypatching. Linux session-evidence, macOS-harness,
integration-contract and failure-log checks passed (1,347 tests, retries disabled),
and lint/format/type gates passed. This is not a fresh live Desktop run; native
macOS and Windows validation remains pending CI. README updates were explicitly
excluded by the requested workflow.
