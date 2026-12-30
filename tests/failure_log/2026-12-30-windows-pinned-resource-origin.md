- date: 2026-12-30
- test: `tests/integration/test_ug_codex_desktop_windows.py::test_ug_codex_desktop_windows_session_commands`
- kind: test bug
- PR: #2683

Run 52827073943 still stopped before the CLI probe because whole-package discovery
found both app/Codex.exe and app/resources/codex.exe. The newly captured public
module 29805 (offset 14217675) establishes the packaged origin: WD exports P,
P passes resourcesPath and the Windows codex.exe name to v, and its bundled source
is join(resourcesPath, executableName). Native runtime may copy/relocate that source;
no runtime branch or role for the other executable is inferred. Module 8892 or the
public flag literal is not needed to choose the packaged origin.

A real two-native fixture reproduced the original exact-one failure before repair.
Add an explicit resources-directory mode and use the installed package/app/resources
at the Windows command callsite. Keep generic exact-one behavior, complete 20,000-entry
scan, full eligible inventory, PE/containment/link/error checks and every journey
assertion. The explicit mode requires one canonical file name, then one qualified
native at that origin. Missing/invalid/external/linked/case-ambiguous origins refuse
without choosing another candidate; no first-match, hash or compatibility tie-breaker.

The regression retains the default ambiguity assertion and verifies opt-in selection
with both candidates still inventoried. Additional cases cover invalid/missing origins,
link boundaries, Windows case aliases and full-scan budget/permission refusal. Real
files drive these checks; only unavailable Windows link/case enumeration boundaries
use narrow component replacements. codex_handoff.py and existing tests remain unchanged.
No production/workflow/live/native probe/CI/auth/network/git action was taken. Native
CLI/GUI behavior still requires the next actual Windows run; this fixes only discovery.
