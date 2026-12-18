"""Offset pagination shared by list handlers and local reports."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Generic, TypeVar

T = TypeVar("T")
MAX_PAGE_SIZE = 100


@dataclass(frozen=True)
class PageRequest:
    number: int = 1
    size: int = 20

    def __post_init__(self) -> None:
        for value in (self.number, self.size):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError("page number and size must be integers")
        if self.number < 1:
            raise ValueError("page number must be at least one")
        if not 1 <= self.size <= MAX_PAGE_SIZE:
            raise ValueError(f"page size must be between 1 and {MAX_PAGE_SIZE}")

    @property
    def offset(self) -> int:
        return (self.number - 1) * self.size


@dataclass(frozen=True)
class Page(Generic[T]):
    items: tuple[T, ...]
    number: int
    size: int
    total_records: int

    @property
    def total_pages(self) -> int:
        return (self.total_records + self.size - 1) // self.size

    @property
    def has_next(self) -> bool:
        return self.number < self.total_pages

    @property
    def has_previous(self) -> bool:
        return self.number > 1 and self.total_pages > 0

    def metadata(self) -> dict[str, int | bool]:
        return {
            "page": self.number,
            "page_size": self.size,
            "total_records": self.total_records,
            "total_pages": self.total_pages,
            "has_next": self.has_next,
            "has_previous": self.has_previous,
        }


def paginate(records: Sequence[T], request: PageRequest) -> Page[T]:
    start = request.offset
    return Page(
        tuple(records[start:start + request.size]),
        request.number,
        request.size,
        len(records),
    )
