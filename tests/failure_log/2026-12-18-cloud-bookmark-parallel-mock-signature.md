- date: 2026-12-18
- test: `tests/test_cloud.py::test_bookmark_listing_is_one_parallel_pass_under_one_deadline`
- kind: change detector
- PR: #2491

The concurrency test's replacement functions did not accept the new deadline argument. Their
signatures now accept it while preserving the existing parallelism and deadline assertions.
