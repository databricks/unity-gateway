- date: 2026-12-17
- test: `tests/test_smart_router_demo_round_three.py::test_doctor_yes_accepts_displayed_large_plan_without_configuring`
- kind: change detector
- PR: #2516

Doctor now checks recipe eligibility without sending inference requests. Verify that --yes does not change this.
