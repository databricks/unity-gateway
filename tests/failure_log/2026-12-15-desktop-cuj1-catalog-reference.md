- date: 2026-12-15
- test: `tests/e2e_cuj/test_cuj1_explicit_models.py::test_cuj_managed_configuration`
- kind: change detector
- PR: #2231

Desktop intentionally consumes a separate catalog. Check its exact path and exact visible admin model IDs in addition to the unchanged CLI catalog and inference/header assertions.
