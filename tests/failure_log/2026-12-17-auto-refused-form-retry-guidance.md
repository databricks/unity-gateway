- date: 2026-12-17
- test: `tests/native_claude/mod_tests/auto-validation.test.ts` — `retrying the unplaced leave-Auto form retains its task`
- kind: caught regression
- PR: #2484

Closing a refused Auto pane cleared the model-selection request before its failure
could display retry guidance. The strengthened existing test observed no guidance.
Feedback now cancels the request on an explicit close or a placed pane closing;
cleanup of refused placement leaves the request available to report its failure.
The existing thrown-placement and superseded-opening checks remain unchanged.
