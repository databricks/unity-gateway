"""Tests for time helpers."""

from datetime import UTC, datetime

import pytest

from tests.owners import TestOwner
from ucode.time_utils import parse_update_time


class TestParseUpdateTime:
    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_whole_second_and_subsecond_forms_compare_chronologically(self):
        earlier = parse_update_time("2026-06-26T05:58:25Z")
        later = parse_update_time("2026-06-26T05:58:25.400Z")
        assert earlier is not None and later is not None
        assert later > earlier  # the case a raw string compare gets wrong

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_offsetless_value_is_pinned_to_utc(self):
        assert parse_update_time("2026-06-26T05:58:25") == datetime(
            2026, 6, 26, 5, 58, 25, tzinfo=UTC
        )

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    @pytest.mark.parametrize("value", [None, "", "not-a-time"])
    def test_missing_or_unparseable_is_none(self, value):
        assert parse_update_time(value) is None
