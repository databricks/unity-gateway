- date: 2026-12-15
- test: `tests/native_claude/test_mod.py::test_auto_validation_native_confirmations[feedback-unsupported-submit]`
- kind: test bug
- PR: #2289

The initial component test could not open the form on Claude 2.1.290 because that version's mod test host has no terminal transcript sink. Move the sequence into the existing native TUI submission case so real model confirmations open the form. The case checks that explicit off preserves the form and routing, then completes the manual model choice. The product's Auto guard is unchanged. Local TUI validation is pending: the network-isolated attempt stopped during native startup before the interactive prompt.
