- date: 2026-12-11
- test: `tests/test_cloud.py::test_agent_help_explains_the_option_boundary`
- kind: test bug
- PR: #2344

On CI the help assertions depended on the runner's terminal width and colour settings, and the Windows shard hit the launcher's Windows refusal because the fixture did not pin a Linux host. Cloud tests now invoke with plain, wide terminal settings and the fixture pins Linux.
