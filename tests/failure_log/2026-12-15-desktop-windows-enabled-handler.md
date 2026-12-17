- date: 2026-12-15
- test: `tests/test_codex_desktop_windows_hook.py::test_enabled_windows_hook_routes_through_generated_command`
- kind: caught regression
- PR: #2231

Windows CI run 49653059192 returned empty output from the enabled generated command. The test now compares a direct real dispatcher invocation with the generated shell invocation to distinguish eligibility/transport failure from Windows shell argument handling. Both must route successfully.

Run 49653950432 showed the direct dispatcher also returns no output and sends no request. The test now reports real runtime eligibility checks before comparing command transport; the cause remains open.

Run 49654937478 confirmed runtime eligibility but still produced no output or request. Failure diagnostics now capture the actual dispatcher's debug log; the cause remains open.

Run 49655913931 reported a caught `JSONDecodeError` before routing. Diagnostics now identify the application source line without printing input data.

Run 49656854246 located the error at decoding the binding argument. Click expands `%PATH%` in Windows command arguments, corrupting the binding's JSON when a literal directory name contains it. Disable that expansion for the internal Codex hook command; native Windows validation remains pending.

Run 49657838189 confirmed direct dispatch and its loopback selection now work, while the generated PowerShell command still fails before the request. Encode native arguments for PowerShell's Windows command-line parsing and recognize the exact old handler for migration; Windows validation remains pending.

Run 49659138780 showed the attempted escaping split arguments, breaking three Windows cases. The Windows command now carries the binding as base64 through the existing option; both exact previous handler forms remain recognizable for migration. Windows shard 47 passed in run 49660301148.
