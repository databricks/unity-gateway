- date: 2026-12-07
- test: Native Claude `/usage` preview at 80 columns
- kind: caught regression
- PR: #2198

The combined usage report exceeded the pane's default height, hiding the savings
row and the button for Claude's Usage screen. The pane now requests full-window
placement, verified on Claude 2.1.337. Claude 2.1.325 ignores that placement and
retains its native scrolling; the preview verifies scrolling to the savings and
opening native Usage. Both previews use a completed session with networking disabled.
