- date: 2026-12-30
- test: `tests/integration/test_ug_codex_desktop_windows.py::test_ug_codex_desktop_windows_session_commands`
- kind: pending investigation
- PR: #2683

Run 52814260584 at ab160b00 passed the former depth boundary, then failed before
the CLI probe with exactly two eligible native candidates. Approved named-case
projection confirms the exact-one assertion, not the depth assertion. Complete
package-relative candidate paths and the pinned Windows app's selector remain
unknown. macOS source or matching binary hashes cannot establish that selector.

Add observation only. Before discovery, record bounded public compiled-code
CLI/app-server override references from the installed package's app/resources.
The shared reader retains macOS's Contents/Resources default and existing limits.
After the complete PE/containment/link/budget-checked scan, record entry/candidate
counts and at most 16 complete eligible package-relative paths of 4096 characters
each, before the exact-one assertion. Explicitly flag diagnostic omissions without
removing any candidate from selection or the ambiguity guard.

Real-file components prove inventory survives missing/ambiguous refusal, output
caps and omissions preserve candidate count, external resources are excluded,
public-code context stays bounded and the macOS default still reads its own root.
Existing macOS reader regressions remain unchanged. No production, workflow,
runtime selection rule, hash deduplication, fallback, task or settings guard changed.
Two eligible candidates still fail honestly. No live/CI/auth/network action was
performed for this increment; native Windows selector, CLI and GUI verification
remain outstanding.
