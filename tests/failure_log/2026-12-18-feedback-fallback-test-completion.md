- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::manual replacement of a placed Auto report releases failed-validation fallback`
- kind: test bug
- PR: #2484

The registered-handler fallback test appended a synthetic task without completing it. The router correctly deferred fallback while that task was active, so the test could not isolate the replaced-report ownership bug. It now sends the normal turn-complete event before replacing the Auto report. Routing must be off after failed validation, then the idle fallback must select the configured main model while the manual report survives. This is controlled component coverage, with no live model or feedback-upload requests.
