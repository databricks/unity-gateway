- date: 2026-12-24
- test: `tests/e2e_cuj/test_cuj12_mdm_provisioning.py::TestCujMdmProvisioning`
- kind: pending investigation
- PR: pending

Main run https://github.com/databricks/unity-gateway/actions/runs/51583309231
(attempt 1, head `1555852162daf03c1918ccdf3512a03fcc92f094`) timed out in
`sudo useradd` after 120 seconds. Cleanup reported that the developer did not
exist. The retry found an existing home and failed creating the prompt directory
with permission denied; later attempts found machine-wide files from provisioning.
The artifact contains the successful provisioning output, but no account-operation
lifecycle or home ownership evidence. The original useradd stall remains unexplained.

Diagnostics only: record start/finish, exit/timeout, CI correlation, numeric account
identity, home/lock-file ownership and modes, and bounded process names/states/wait
channels around useradd, prompt-directory creation, pkill and userdel. No command
arguments, environment, credentials, file contents or subprocess output are archived.
The existing CUJ artifact upload includes `account-<operation>-{start,finish}.json`.
A recurrence can distinguish incomplete account creation, surviving account commands,
and home ownership mismatches; wait channels can be unavailable to an unprivileged
observer. Collection failures do not replace the original command result or exception.
No product behavior, assertions, retries or command timeouts change.

Local regression tests execute real successful, failing and timed-out subprocesses,
check artifact privacy, preserve unchecked cleanup exits, and exercise missing artifact
storage and snapshot failure. Full privileged provisioning requires a clean disposable
runner and the dedicated CI credentials; it is not safe to run on a developer Arclet.
The Docker image's build-time useradd has no timed fixture/retry lifecycle and is not
changed. No other runtime useradd call exists in the test suites.
