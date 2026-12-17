- date: 2026-12-13
- test: `tests/integration/test_ug_codex_v2_routing.py::test_ug_codex_native_v2_plain_assignment_routing[saved]`
- kind: test bug
- PR: #2386

In [CI run 49133005969](https://github.com/databricks/unity-gateway/actions/runs/49133005969),
Codex named a model when spawning the child. Named models intentionally bypass smart routing,
so the test observed no route selection. Ask the parent to omit the model argument; the live
routing, child completion, selected-model and assignment assertions remain unchanged.
