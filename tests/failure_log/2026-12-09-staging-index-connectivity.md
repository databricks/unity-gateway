- date: 2026-12-09
- test: Windows staging Claude and Copilot integration setup
- kind: pending investigation
- PR: #2253

Diagnostics only; the connectivity failure remains unresolved. In main CI run
48260266555, jobs 148152207291, 148152207420 and 148152207424 failed before tests:
uv could not connect to the internal PyPI proxy to fetch hatchling or
uv-dynamic-versioning build requirements. The logs do not distinguish DNS, TCP,
or TLS failure; no matching open repair PR was found.

After a checkout wheel build fails, retain index-connection.log in the existing
integration evidence artifact. It records CI identity, shard, Python/platform,
and timestamped DNS/TCP/TLS observations, with a ten-second process limit.
Only hostname/port are used; no HTTP request, credentials, URL paths, query,
response content, or raw exception messages are captured. The probe is direct,
uses Python's default TLS trust and checks one resolved address; it is a follow-up
observation, not uv's connection trace or proof of the original failure's cause.

Related paths: all checkout builds through run_integration.py share this capture,
including standalone installation/headless and live agent lanes. Published-version
and supplied-wheel runs do not perform this build. Cowork's separate offline
build-wheel transfer already avoids this metadata request; it is unchanged.
No assertions, retry limits, or successful-run deadlines change. Native Windows
capture on recurrence is still needed. Local subprocess checks cover TCP success,
TLS failure, refused connections, artifact privacy and nonfatal capture errors.

The container COPY and dockerignore include both runner helpers; an isolated
subprocess exercises its copied Python file set without checkout imports.
For a minimal archive build, include scripts/ci_http_retry.py and
scripts/ci_index_probe.py alongside scripts/run_integration.py, tests/integration
and tests/fixtures. The existing README archive example omits helper modules;
README changes were explicitly excluded from this investigation. A full-context
Docker build uses the updated dockerignore. No container image was built locally.
