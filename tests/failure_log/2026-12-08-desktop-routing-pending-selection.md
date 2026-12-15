- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py::test_pending_route_cannot_audit_or_rewrite_after_invalidation`
- kind: caught regression
- PR: #2231

Eligibility was checked only before routing. Disabling or replacing opt-in while
the classifier request was pending could still emit a rewritten child request
and decision audit after disable completed. The production fix rechecks current
eligibility immediately after selection, before audit or rewrite.

Regression cases change actual state/files during the classifier call: off,
off then on, a changed native catalog, a changed workspace, and a malformed
ownership record that makes the post-selection eligibility read raise. Require
that classification ran and that invalidation emits no output, decision file,
or session-log entry. Existing success coverage still requires a routed child
and unchanged parent configuration. These are local component checks, not
native Desktop execution evidence.

Historical: the current pending-selection test covers four invalidations, not every former transition listed above.
