- date: 2026-12-22
- test: `tests/integration/test_ug_codex_desktop_macos.py` (all three desktop journeys)
- kind: pending investigation
- PR: #2655

Harness-latest run 51182383619, attempt 1, head
`be7180b397522f678d29d5b30cb950412358fac9`, failed all three journeys waiting
for Engineering onboarding in ChatGPT 26.1218.42203. Each recorded AX tree has
193 application/menu rows and no window. The retained app-log tail repeatedly
reports computer-use-worker `statusItemMenuState` failures with
`AESendMessage failed with -1712`; it does not identify the Apple Events recipient
or establish why onboarding has no window. No root-cause fix is claimed.

This diagnostics-only, test-harness-only change saves a bounded lifecycle artifact
from the shared MacApp launch/tree/exit boundary, with process exit status before
cleanup, AX trust/window/error counts, independent normal-layer WindowServer
window counts, app activation/launch state, timings and CI/test identity. This can
separate process death, an unfinished/hidden launch, and a window that exists but
is not exposed in AX. First-observed window times survive the 128-event cap;
windows appearing only between existing tree reads remain unobserved. No new UI
text or credentials are collected. Collection errors cannot replace the original
failure, and assertions, retries and timeout values are unchanged.

Retrieve `chatgpt-lifecycle.json` under each test's artifacts in
`harness-latest-desktop` (or `integration-codex-desktop-macos` for the pinned lane).
Linux component tests exercise a controlled missing-control failure and the
artifact/privacy/failure-isolation paths. Native macOS collection, app-internal
Apple Events targets and Automation permission state remain unverified.

In run 51449553865 all four journeys again lacked an AX window, despite a running
app and nonzero WindowServer window counts; none were reported onscreen. The same
Apple Events error also appeared in passing run 50910748352, so it does not establish
cause. Additional bounded counts distinguish nonempty WindowServer frames that
intersect the main display from zero-sized or off-display frames. They do not expose
coordinates or window titles, establish visibility on other displays, or identify
why a window is absent. The cause remains unresolved.
