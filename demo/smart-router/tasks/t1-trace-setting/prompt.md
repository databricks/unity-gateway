Where does `retry.max_attempts` get its value at runtime, and what can override it?

Trace the setting through this project. Write `ANSWER.json` at the project root
using exactly these keys and value types (the values below are placeholders,
not suggested answers):

```json
{
  "default_value": 0,
  "default_defined_in": "relative/path.py",
  "precedence_highest_first": ["layer-name"],
  "env_vars": ["VARIABLE_NAME"],
  "legacy_env_var_rule": "explain when the legacy variable is used",
  "cli_flag": "--flag-name",
  "clamp_max": 0,
  "clamp_defined_in": "relative/path.py"
}
```

Use `cli`, `env`, `file`, and `default` as the four layer names. `env_vars`
should list only the variables that can set this particular setting. Paths
must be relative to the project root. Describe how the primary and legacy
variables interact, including what happens if the primary is set but empty.
Report the upper bound on the effective retry count, not just the loaded value.

Do not modify source files, tests, or other project files; only add `ANSWER.json`.
