- date: 2026-12-30
- test: `tests/test_launcher.py::TestSpawnAndWait::test_an_interrupt_reaches_the_child_once`, `tests/test_launcher.py::TestSpawnAndWait::test_spawn_and_wait_passes_interrupts_on`
- kind: test bug
- PR: #2830

Found in review of #2809, not from a red run. The child sent SIGINT to ug as soon as it started,
so the signal could land before `passing_on_interrupts` installed ug's handler. That tested the
wrong path, with no product change involved. The child now waits for a ready file that the test
writes from inside `passing_on_interrupts`, and exits 9 if the file never appears.
