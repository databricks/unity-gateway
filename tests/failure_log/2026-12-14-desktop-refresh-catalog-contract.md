- date: 2026-12-14
- test: `tests/test_codex_desktop_routing.py::test_refresh_respects_catalog_removed_by_configure`
- kind: change detector
- PR: #2231

The old refresh case required rebuilding a catalog after normal configure
removed its reference. The intended contract now preserves configure's native
discovery choice and disables Desktop routing with guidance. The case now
requires no catalog rebuild and no reinstated reference; ordinary configure
coverage separately exercises both static catalogs and native discovery.

Historical: current configure installs a separate Desktop catalog. Unscoped gateway discovery refreshes it only for the matching workspace; explicit off remains off.
