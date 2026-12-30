- date: 2026-12-12
- test: `tests/native_claude/test_mod.py::test_recipe_native_wire`
- kind: caught regression
- PR: #2470

Legacy requests sent `smart_router_recipe_name` through gateway V2 to strict validation, causing HTTP 400; V3 strips it.
On 2.1.321+ the mod retains attribution for UC, Auto and Model Provider Service routes but removes it from legacy routes.
The legacy direct and Auto cases failed on the unchanged stack (2 failed, 3 passed); all 5 passed with the fix.
