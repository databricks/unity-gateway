- date: 2026-12-11
- test: `tests/test_cloud.py::test_deprecated_ssh_command_opens_a_shell_with_a_warning`
- kind: change detector
- PR: #2344

`ug cloud shell` now opens the login shell over the launcher's own direct OpenSSH endpoint (same
host-key-strict transport) and lands in the agent's working directory with a fallback to the home
directory, instead of exec-ing `databricks sandbox ssh`. The deprecated-`ssh` test asserted the
exec'd argv was the CLI's; it now asserts the direct ssh argv and the endpoint's host alias, and a
new `test_shell_opens_in_the_agent_directory_with_login_shell` covers the directory behavior.
