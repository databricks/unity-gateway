- date: 2026-12-31
- test: `tests/test_model_tests_runner.py::test_the_test_server_lists_and_answers_get_image`
- kind: change detector
- PR: #2853

The test server used to delete the picture as it started, and this test pinned that a second server start refuses get_image. Antigravity starts the server twice and keeps the second process, so every call was refused. Each process now reads the masked file as it starts, and the file goes once a call is answered. The test now checks that the file isn't a PNG, a wrong key serves nothing, the file is gone after an answered call, and a server started after that refuses.
