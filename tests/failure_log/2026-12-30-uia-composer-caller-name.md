- date: 2026-12-30
- test: `tests/test_windows_uia.py::test_native_composer_replacement_preserves_caller_name_predicate`
- kind: test bug
- PR: #2683

Run 52845225230 at 4f433428 reached the second chat after New chat, then its type
action at index 171 failed at the unchanged 45-second focus deadline. Approved
metadata recorded one visible edit, zero matching edits, zero replacements and
two refocuses. The settings-after-isolation assertion was not reached. No actual
editor names, values or runtime IDs were inspected or retained; the native editor
name or replacement details cannot be inferred from this projection.

Source independently establishes a harness contract bug: type_prompt requests an
editor without a name, Find-Target omits that name predicate, but the click freezes
the observed Name and Find-UniqueComposer later requires it. Retain the original
caller name instead. Unnamed reacquisition accepts exactly one enabled/on-screen
editor in the same owned process. Explicit names retain the initial click's exact
case-sensitive match and existing whitespace normalization. No unique match still
refuses typing; process ownership, focus checks and deadlines stay unchanged.

The existing native two-editor fixture now gives its composer an explicit neutral
name and requests it. This necessary input adjustment preserves its two-visible,
one-matching assertions and exact typed/search values after replacement, rather
than depending on the removed implicit blank-name restriction. Four new real WPF
cases use the actual UIA driver for unnamed/renamed unique recovery, explicit-name
case-change refusal, unnamed ambiguity and duplicate explicit-name refusal, also
excluding hidden/disabled editors. No primary mock, coordinates, internal command,
value fallback, functional retry, timeout increase or live journey change is added.
The native typing cases acquire one bounded input lock shared across pytest workers;
independent topmost forms must not compete for the same keyboard during these checks.

Native Windows and PowerShell are unavailable locally. Keep their prerequisite
failures and existing native-only platform convention honest; source/collection
and other local checks are not Windows before/after proof. The approved live
failure and source mismatch justify this repair. Windows run 52853083645 at
`6f58519f` passed all five native WPF typing cases and completed second-chat and
Back/Forward status receipts through the final settings assertion. Both settings
checks and task-aware routing still failed; this verifies UI recovery only.
Cleanup instrumentation and its README
paragraph, product, workflow, readiness and all journey assertions are preserved.
