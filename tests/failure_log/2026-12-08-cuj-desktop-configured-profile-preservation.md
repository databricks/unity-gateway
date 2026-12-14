- date: 2026-12-08
- test: `tests/test_e2e_cuj_helpers.py::test_enable_claude_desktop_preserves_an_existing_configured_library`
- kind: test bug
- PR: #2212

The CUJ session keeps one isolated home for a class. Repeating Desktop fixture setup after
configuration must not overwrite its existing personal profile or reset metadata to select
the personal fixture. Main's directory-reuse fix already allows both directories to exist,
but its unconditional fixture writes still replace those bytes and discard managed entries.
The new real-filesystem regression fails against main with and without an existing personal
fixture because metadata loses the managed profile, selected ID and unrelated settings.

Setup now seeds only missing personal files and adds a missing personal metadata entry without
changing the selected profile or other entries. When that entry already exists, metadata and
personal bytes are left untouched. Repeated setup, managed-profile preservation and the existing
file-versus-directory rejection controls remain covered. This is a test-helper fix only; product
source and live task/model/routing assertions are unchanged. Offline checks do not establish
live Desktop or gateway coverage.
