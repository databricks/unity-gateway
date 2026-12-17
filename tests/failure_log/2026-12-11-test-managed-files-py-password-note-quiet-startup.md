- date: 2026-12-11
- test: `tests/test_managed_files.py` password-note tests
- kind: change detector
- PR: #2344

`_print_password_note` moved from `print_note` to `ui.print_important` so a Sandbox launch with
`UCODE_QUIET_STARTUP=1` still shows the "Enter password to configure …" note. The tests captured
that note by patching `managed_files.print_note`, so they failed (or raised on the missing
attribute) after the seam changed. The assertions are unchanged; the patches now patch
`managed_files.print_important`.
