"""Grade a setting trace without importing or executing candidate source."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _support import check, entrypoint, unchanged_check

TASK = "t1-trace-setting"
KEYS = {
    "default_value", "default_defined_in", "precedence_highest_first", "env_vars",
    "legacy_env_var_rule", "cli_flag", "clamp_max", "clamp_defined_in",
}


def verify(workdir, original):
    checks = [unchanged_check(workdir, original, exclude_answer=True)]
    path = workdir / "ANSWER.json"
    if path.is_symlink() or not path.is_file():
        return checks + [check("answer_exists", False, "ANSWER.json must be a regular file")]
    try:
        answer = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        return checks + [check("answer_json", False, str(exc))]
    if not isinstance(answer, dict):
        return checks + [check("answer_schema", False, "expected a JSON object")]
    checks.append(check("answer_schema", set(answer) == KEYS, f"expected keys {sorted(KEYS)}"))
    for key, expected in (("default_value", 3), ("clamp_max", 10)):
        value = answer.get(key)
        checks.append(check(key, type(value) is int and value == expected,
                            f"expected {expected}; got {value!r}"))
    paths = {"default_defined_in": "tinyledger/config/defaults.py",
             "clamp_defined_in": "tinyledger/retry.py"}
    for key, expected in paths.items():
        value = answer.get(key)
        ok = isinstance(value, str) and value.replace("\\", "/").endswith(expected)
        checks.append(check(key, ok, f"expected path ending in {expected}; got {value!r}"))
    value = answer.get("precedence_highest_first")
    normalized = [item.strip().lower() for item in value] if (
        isinstance(value, list) and all(isinstance(item, str) for item in value)
    ) else None
    checks.append(check("precedence", normalized == ["cli", "env", "file", "default"],
                        f"got {value!r}"))
    value = answer.get("env_vars")
    ok = (isinstance(value, list) and all(isinstance(item, str) for item in value)
          and set(value) == {"TINYLEDGER_RETRY__MAX_ATTEMPTS", "TL_RETRIES"})
    checks.append(check("env_vars", ok, f"got {value!r}"))
    value = answer.get("legacy_env_var_rule")
    checks.append(check("legacy_env_var_rule", isinstance(value, str) and bool(value.strip()),
                        "provide a non-empty explanation; prose is not semantically graded"))
    value = answer.get("cli_flag")
    checks.append(check("cli_flag", isinstance(value, str)
                        and value.strip() == "--retry-max-attempts", f"got {value!r}"))
    return checks


if __name__ == "__main__":
    raise SystemExit(entrypoint(TASK, verify))
