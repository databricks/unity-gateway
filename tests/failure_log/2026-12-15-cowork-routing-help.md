- date: 2026-12-15
- test: `tests/test_cowork_routing.py::test_cowork_smart_routing_without_action_shows_examples_without_loading_state`
- kind: caught regression
- PR: #2406

The bare command rejected a missing action without listing examples. It now shows help before loading state. [PR](https://github.com/databricks/unity-gateway/pull/2406)
