- date: 2026-12-14
- test: `tests/test_codex_desktop_routing.py::test_normal_codex_configure_controls_catalog_after_opt_in`
- kind: test bug
- PR: #2231

The shared local catalog fixture requires an absolute native-command input.
The new ordinary-configure case passed the normal bare Codex binary name to
that seam, unlike explicit Desktop preparation. Supply the fixture's absolute
test binary as the agent input so both real writers exercise the same isolated
native-command seam without weakening catalog or configuration assertions.

The workspace-switch case also began with a user-owned native provider. Ordinary
configure correctly preserved its old URL, so the new workspace was ineligible.
Select the matching provider URL as scenario input before configure; keep the
runtime provider guard and preservation behavior unchanged.

Windows CI found the workspace-switch case comparing bytes across two different
catalog writers: Desktop writes LF, while normal configure uses Windows CRLF.
Compare their parsed catalog contents, then snapshot normal configure's actual
bytes and require the subsequent on/off cycle to preserve those exact bytes.

Historical: the named backup/restoration case and former fixture shape no longer exist.
