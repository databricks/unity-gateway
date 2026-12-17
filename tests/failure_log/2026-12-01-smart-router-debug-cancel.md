- date: 2026-12-01
- test: Native debug cancellation during capture
- kind: caught regression
- PR: #1982

The Close button explicitly cancels before closing the pane. A later native Claude 2.1.325 probe confirmed that close events also reach the calling plugin. The original claim that native dispatch skips that hook remains unverified on earlier versions.
