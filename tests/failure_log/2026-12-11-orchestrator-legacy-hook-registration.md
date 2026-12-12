- date: 2026-12-11
- test: `tests/test_smart_router.py::test_legacy_hook_deferral_still_notes_the_spawn`, `tests/test_smart_router.py::test_mod_routing_suppresses_only_the_matching_legacy_hook`, `tests/test_smart_router.py::test_failed_mod_decision_does_not_replay_through_legacy_hook`
- kind: change detector
- PR: #2358

Rebasing onto #2306's marker-lifetime fix exposed three native-mod fixtures that omitted the legacy-hook registration signal. Native routing now creates a suppression marker only when a matching legacy hook is installed, so the fixtures no longer described their intended coexistence scenario. Set `_legacy_hook_registered` in those three payloads, matching the native mod. Preserve every original assertion, including suppression, spawn tracking, and one routing attempt after failure.
