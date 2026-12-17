- date: 2026-12-13
- test: `tests/test_codex_desktop_routing.py::test_on_prepares_and_validates_missing_catalog_without_changing_parent`, `tests/test_codex_desktop_routing.py::test_on_repairs_ug_catalog_to_candidates_and_aliases`
- kind: caught regression
- PR: #2231

With a Codex bundle containing `gpt-6.3-astra` and workspace candidates that omitted it, Desktop
catalog setup imported the full bundled list into the picker. Re-running `on` also kept extra
bundled rows in the referenced UG catalog. Catalog preparation now uses bundled entries only as
metadata templates, and repairs the standard UG-owned catalog to the current candidates and exact
canonical aliases in the same transaction as routing setup. Foreign catalogs remain untouched.

Superseded: unrestricted configure retains bundled models. Managed static lists remain restricted; enabling routing no longer repairs the catalog.
