- date: 2026-12-04
- test: `tests/test_cowork_routing.py::test_config_uses_profile_models_without_persisting_auth`
- kind: test bug
- PR: #2109

The new assertion rejected `claude-sonnet-4-6` anywhere in the rendered log, but the fixture
also offered a separate unlabelled Sonnet candidate. Narrowed the assertion to reject the
encoded alias while checking that the selected model uses `Team Sonnet`; product behavior did
not change.
