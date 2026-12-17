"""Integer minor-unit arithmetic with decimal, half-up boundary rounding."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

CURRENCY_DIGITS = {"USD": 2, "EUR": 2, "GBP": 2, "JPY": 0, "KWD": 3}


def currency_digits(currency: str) -> int:
    try:
        return CURRENCY_DIGITS[currency.upper()]
    except KeyError as exc:
        raise ValueError(f"unsupported currency: {currency}") from exc


def require_minor_units(value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("amounts must be integer minor units")


def to_minor(value: str | Decimal, currency: str = "USD") -> int:
    """Avoid binary floats at the API boundary to preserve exact input."""
    if not isinstance(value, (str, Decimal)):
        raise TypeError("decimal amounts must be strings or Decimal values")
    try:
        decimal = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("invalid decimal amount") from exc
    if not decimal.is_finite():
        raise ValueError("amount must be finite")
    scale = Decimal(10) ** currency_digits(currency)
    return int((decimal * scale).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def format_minor(value: int, currency: str = "USD") -> str:
    require_minor_units(value)
    digits = currency_digits(currency)
    sign = "-" if value < 0 else ""
    absolute = abs(value)
    if digits == 0:
        return f"{sign}{absolute}"
    scale = 10 ** digits
    major, minor = divmod(absolute, scale)
    return f"{sign}{major}.{minor:0{digits}d}"


def multiply_ratio(amount: int, numerator: int, denominator: int) -> int:
    require_minor_units(amount)
    require_minor_units(numerator)
    require_minor_units(denominator)
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    sign = -1 if amount * numerator < 0 else 1
    quotient, remainder = divmod(abs(amount * numerator), denominator)
    return sign * (quotient + int(remainder * 2 >= denominator))


def allocate(amount: int, weights: list[int]) -> list[int]:
    """Largest-remainder allocation; ties favor earlier recipients."""
    require_minor_units(amount)
    if not weights:
        raise ValueError("at least one weight is required")
    for weight in weights:
        require_minor_units(weight)
    if any(weight < 0 for weight in weights) or sum(weights) == 0:
        raise ValueError("weights must be non-negative with a positive sum")
    total = sum(weights)
    shares = [abs(amount) * weight // total for weight in weights]
    remainders = [abs(amount) * weight % total for weight in weights]
    leftover = abs(amount) - sum(shares)
    order = sorted(range(len(weights)), key=lambda i: (-remainders[i], i))
    for index in order[:leftover]:
        shares[index] += 1
    return [-share for share in shares] if amount < 0 else shares


@dataclass(frozen=True)
class Money:
    minor: int
    currency: str = "USD"

    def __post_init__(self) -> None:
        require_minor_units(self.minor)
        normalized = self.currency.upper()
        currency_digits(normalized)
        object.__setattr__(self, "currency", normalized)

    def _same_currency(self, other: "Money") -> None:
        if self.currency != other.currency:
            raise ValueError("currency mismatch")

    def __add__(self, other: "Money") -> "Money":
        self._same_currency(other)
        return Money(self.minor + other.minor, self.currency)

    def __sub__(self, other: "Money") -> "Money":
        self._same_currency(other)
        return Money(self.minor - other.minor, self.currency)

    def display(self) -> str:
        return f"{self.currency} {format_minor(self.minor, self.currency)}"

    def split(self, weights: list[int]) -> list["Money"]:
        return [Money(part, self.currency) for part in allocate(self.minor, weights)]
