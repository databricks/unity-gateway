- date: 2026-12-05
- test: `scripts/cowork-inference/test-task.ps1 -Capability routing`
- kind: pending investigation
- PR: #2126

In scheduled run 47466790883, job 145505561794, the Windows routing parent
misread two successful child results containing the `routing-proof-...` file value
as routing metadata and started a third child. That child stalled and the parent
never completed. The reason for the stall remains unknown.

Replace the file task on both platforms with a simple delegated greeting; no file or
specific response is asserted. The parent and at least one routed child must still
complete successfully, and decision/model correlation remains required. The Windows
preparation self-check covers both modes; this does not establish the cause of the
child stall or guarantee that future inference calls will finish.
