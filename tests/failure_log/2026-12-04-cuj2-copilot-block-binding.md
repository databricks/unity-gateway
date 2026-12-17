- date: 2026-12-04
- test: `tests/e2e_cuj/test_cuj2_mps_mcp.py::TestCuj2CopilotInference::test_cuj_copilot_inference`
- kind: pending investigation
- PR: #2113

[CI job](https://github.com/databricks/unity-gateway/actions/runs/47416624695/job/145334219908)
at `7e554787c313cd44b7d71883e2f1bc8c44b8f68e` failed both attempts after Copilot
1.0.91 successfully read the hidden file and answered on the expected Haiku model.
Each recorded exchange contained HTTP 400, then HTTP 200 with tool use, then HTTP 200
with the final answer. The test incorrectly required HTTP 200 from every attempt.

A local protocol probe of the pinned Copilot binary confirms its native retry removes
only `thinking.block_binding` after a `thinking.adaptive.block_binding: Extra inputs
are not permitted` validation error; an unrelated error does not trigger that recovery.
The shared evidence helper now recognizes only this specific error and exact payload
change, and still requires the retry's nonempty HTTP 200. The CUJ retains its completed
file task, native-model and per-request provider/model checks. Negative component cases
reject unrelated errors, missing/failed retries, and other payload changes.

The CI artifact omits the raw error message and retried payload; the precise validation
wording and payload delta in that live run cannot be independently rechecked from it.
Fresh live validation requires the CUJ service-principal credentials, unavailable locally.

The [follow-up job](https://github.com/databricks/unity-gateway/actions/runs/47428895417/job/145377529503)
includes `0a47ef1` and still fails on the recovered HTTP 400. Its artifact again omits
the raw error and retry payload. The controlled probe's exact error envelope/wording
therefore remains unconfirmed for the live failure. Added diagnostics report only
allowlisted envelope/validation labels and retry-delta categories, without archiving
free-text errors or request values. Recovery acceptance remains unchanged pending evidence.

[The diagnostic run](https://github.com/databricks/unity-gateway/actions/runs/47431088174/job/145385000084)
establishes that the live gateway uses a plain-text `message` with the known adaptive
block-binding/extra-input markers, and the next same-context payload removes only
`thinking.block_binding`. The parser previously required a JSON-encoded message object.
It now accepts the plain-text envelope for Copilot too, retaining exact error-text and
full retry-payload checks. Fresh live confirmation of this parser correction is pending.

The next [live run](https://github.com/databricks/unity-gateway/actions/runs/47432318435/job/145389330833)
confirms the plain message contains additional wording: exact-message equality is false,
while the known validation path/class and exact block-binding-only retry delta remain.
Match that specific path followed by the extra-input validation phrase in the same
clause, allowing surrounding context and whitespace. Keep full retry-payload identity,
known option, successful response and task/model checks mandatory.
