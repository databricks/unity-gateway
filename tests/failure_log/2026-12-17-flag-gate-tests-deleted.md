- date: 2026-12-17
- test: `tests/test_smart_routing_effort.py::test_routed_effort_acceptance_follows_the_revision_record`
- kind: change detector
- PR: #2475

Routed-effort acceptance now follows the session revision. Revision-record tests replace the obsolete flag-only wiring and Claude session-override assertions. Negative parsed-effort and first-prompt effort checks remain covered. Legacy no-selector routed launches retain their effort flag until its retirement.
