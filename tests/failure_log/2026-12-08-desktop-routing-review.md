- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py::test_configure_scope_preserves_opt_in_boundary`
- kind: test bug
- PR: #2231

The Windows global-scope case tried to install a missing Databricks CLI because
its bootstrap boundary was not isolated. The former workspace-command double
also called routing refresh itself, so a passing test did not prove that Codex
configuration actually refreshed routing. The six bare/user/global and opt-in
on/off cases now run the real CLI configuration, agent dispatch, Codex writer,
and refresh. Authentication, discovery, binary installation, and privileged
file replacement are isolated; files and saved state verify configuration ran.
No dependency downloads or test skips are needed.

Review also found routing/auth fallback tests could pass before reaching their
intended failure. They now require evidence that the router or token boundary
ran, and rejected routing preserves the original task name through the actual
routing function. Removed the implementation-only status wording assertion;
retained off-state and re-enable-command semantics.

Related caught regressions: expected Desktop refresh errors could fail Codex
configuration after state was saved, and workspace/provider/catalog changes
could leave routing enabled or disable it silently. Configuration now warns and
continues for expected file/configuration/lock errors, while explicit enable
remains strict. Refresh disables an incompatible native configuration and removes
only an unchanged owned hook, warning with the re-enable command. Regression
cases exercise malformed records/hooks, lock timeout, selected native profiles,
malformed TOML/catalogs, no matching native models, and retained edited hooks.
Unexpected implementation errors still propagate. Disabled ownership records and
the shared lock remain for edited-hook provenance and locking correctness.

Validation is component-level with temporary native-shaped files. Native Desktop
launch, hook approval, live routing, and native Windows execution are not covered
by these local checks.

Historical: the former scope test and ownership-record cleanup design no longer exist. Current configuration and fallback tests cover narrower scenarios.
