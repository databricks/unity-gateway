- date: 2026-12-30
- test: `tests/test_launcher.py::test_real_process_handoff_preserves_binary_stdio`
- kind: pending investigation
- PR: #2683

Run 52834521530 reached GUI discovery but retained zero setup/restart events and
no first interaction. The public launcher omits explicit stdio on its Windows
spawn; local CPython source provides a transport hypothesis, not actual Windows
GUI handle proof or runtime unreadiness. Production and readiness code stay unchanged.

Add a real standalone parent calling unchanged launcher.exec_or_spawn with a
standard installed Python child. Console controls run on Linux and Windows;
Windows adds pythonw.exe GUI-subsystem cases, with a missing executable failing
as a prerequisite. Fixed binary stdin must reach EOF and exact stdout/stderr
must survive separate/merged capture while status 0/7 propagates. No primary
subject mock, fake agent/service, import replacement, dependency or native agent probe.
A direct runtime control supplies explicit pipes to validate the Python fixture
before a handoff failure can be attributed to the unchanged launcher.

Closed-standard-descriptor cases require a no-I/O child to preserve status, so a
future forwarding change cannot assume all descriptors exist. Process groups or
owned Windows jobs, bounded communication/cleanup and disabled reruns prevent
stuck fixtures or repeated failures. Only fixed synthetic counts, hashes, exact-match
and status flags are asserted; raw output, argv/environment and receipt extras
are not exported. Child-side source hash verifies the actual launcher is exercised.

Original passing tests and production/workflow/Desktop/readiness files remain
unchanged. Linux console checks are not Windows GUI evidence. The parent will
review this test-only patch before one CI run; unchanged Windows must demonstrate
the failure before a production IO fix is justified. If it passes, do not claim
a launcher bug or weaken readiness; investigate the remaining transport boundary.
