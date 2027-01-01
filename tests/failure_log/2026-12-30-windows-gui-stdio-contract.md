- date: 2026-12-30
- test: `tests/test_launcher.py::test_real_process_handoff_preserves_binary_stdio`
- kind: caught regression
- PR: #2683

Run 52834521530 reached GUI discovery but retained zero setup/restart events and
no first interaction. This initially motivated an independent standard-runtime
handoff contract rather than a readiness bypass.

A real standalone parent calls launcher.exec_or_spawn with a
standard installed Python child. Console controls run on Linux and Windows;
Windows adds pythonw.exe GUI-subsystem cases, with a missing executable failing
as a prerequisite. Fixed binary stdin must reach EOF and exact stdout/stderr
must survive separate/merged capture while status 0/7 propagates. No primary
subject mock, fake agent/service, import replacement, dependency or native agent probe.
A direct runtime control supplies explicit pipes to validate the Python fixture
before a handoff failure can be attributed to the launcher.

Closed-standard-descriptor cases require a no-I/O child to preserve status, so a
forwarding cannot assume all descriptors exist. Process groups or
owned Windows jobs, bounded communication/cleanup and disabled reruns prevent
stuck fixtures or repeated failures. Only fixed synthetic counts, hashes, exact-match
and status flags are asserted; raw output, argv/environment and receipt extras
are not exported. Child-side source hash verifies the actual launcher is exercised.

Run 52842044610 at e779eb63 established the Windows before-failure: both direct
runtime controls, four console handoffs and four all-closed cases passed, while
all four GUI handoffs returned 1 instead of requested 0/7, with zero captured
synthetic output and no child receipt. The validated projection is retained in
`codex-sr-commands-evidence/run-52842044610/windows-gui-stdio-validated-differences.json`
in the durable evidence checkout. This establishes a general redirected GUI I/O
handoff defect, not the cause of Desktop's setup-event failure.

The Windows-only fix validates raw descriptors 0/1/2 with os.fstat and explicitly
passes valid descriptors to the existing subprocess wrapper. Only EBADF marks a
descriptor absent. Mixed sets use DEVNULL for absent members; all-absent launches
retain omitted stdio. Other query errors propagate. Default close_fds and CPython's
restricted handle list remain; POSIX exec, argv resolution, signals, wait/status,
detached launch, Desktop and readiness code do not change.

Real mixed-absence regressions close every proper nonempty subset of descriptors,
require exact surviving output/input and 0/7 status, and retain only synthetic
counts/hashes/flags. Narrow fstat-boundary cases reproduce missing error propagation
before the source fix. Existing binary/merged/status/closed assertions stay intact;
mock call expectations add only explicit stdio. Linux checks do not establish a
Windows after-pass, Desktop causality or native acceptance; actual Windows remains
required. Run 52853083645 at `6f58519f` supplies that independent Windows after-pass:
all 54 launcher cases passed, including direct controls, eight binary handoffs,
four all-closed cases, 24 mixed-stream cases and six descriptor-query error cases.
Desktop's unchanged setup-restart gate also opened. Native routing and saved
settings assertions still failed, so this does not establish full acceptance.
