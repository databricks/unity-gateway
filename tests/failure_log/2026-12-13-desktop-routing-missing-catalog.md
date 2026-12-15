- date: 2026-12-13
- test: `tests/test_codex_desktop_routing.py::test_on_prepares_and_validates_missing_catalog_without_changing_parent`
- kind: caught regression
- PR: #2231

Ordinary Codex configure can leave native model discovery active without a
`model_catalog_json` reference. Desktop routing treated that as an empty catalog
and refused activation even with configured models. Opt-in now builds and
validates the normal UG catalog before committing its reference, hook, and
ownership record together. Failures and concurrent edits preserve user files.
Exact hidden canonical GPT aliases are eligible. Managed workspace and source
checks prevent cached inventory or bundled defaults from expanding current or
legacy managed model lists. Component tests isolate the native subprocess seam;
they do not prove live Desktop inference.

Superseded: configure prepares the catalog; `on` refuses a missing catalog instead of rebuilding it.
