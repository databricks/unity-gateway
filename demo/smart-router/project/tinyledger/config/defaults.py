"""Built-in settings and the conversions accepted by every input layer."""

from typing import Any

DEFAULTS: dict[str, Any] = {
    "retry.max_attempts": 3,
    "retry.base_delay": 0.05,
    "retry.max_delay": 1.0,
    "ledger.currency": "USD",
    "ledger.page_size": 20,
    "export.format": "csv",
    "export.include_void": False,
}

SETTING_TYPES = {
    "retry.max_attempts": int,
    "retry.base_delay": float,
    "retry.max_delay": float,
    "ledger.currency": str,
    "ledger.page_size": int,
    "export.format": str,
    "export.include_void": bool,
}


def parse_value(key: str, value: Any) -> Any:
    """Reject typos instead of silently leaving a configured setting unused."""
    if key not in SETTING_TYPES:
        raise ValueError(f"unknown setting: {key}")
    target = SETTING_TYPES[key]
    if target is bool:
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in {"true", "yes", "1", "on"}:
            return True
        if text in {"false", "no", "0", "off"}:
            return False
        raise ValueError(f"invalid boolean for {key}: {value!r}")
    if target is int and isinstance(value, bool):
        raise ValueError(f"invalid integer for {key}: {value!r}")
    try:
        return target(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid value for {key}: {value!r}") from exc
