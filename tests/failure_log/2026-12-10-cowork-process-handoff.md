- date: 2026-12-10
- test: macOS Cowork desktop tasks
- kind: test bug
- PR: #2274

Shared-session CI passed inference, then rejected the live Desktop PID at file-task
handoff. The process check compared raw bytes from `ps` with a path string, so a live
process always failed validation. Read text explicitly, then compare the executable from
the untruncated command line, allowing launch arguments
while rejecting unrelated processes. A real subprocess regression reproduces the false
exit and verifies both live-process recognition and termination.
