"""Checks for the desktop app model-search driver's safe input recovery."""

import re

import pytest

from tests.integration.utils.copilot_app import _search_models


class SearchWindow:
    def __init__(self, *, duplicate=True, clear_works=True):
        self.value = ""
        self.types = 0
        self.clears = 0
        self.duplicate = duplicate
        self.clear_works = clear_works

    def press(self, kind, name, timeout=60):
        if kind == "button":
            assert name == r"^Clear model search$"
            if self.clear_works:
                self.value = ""
            self.clears += 1
        else:
            assert kind == "entry"
            assert name == r"^Search models$"

    def key(self, *keys):
        # The original Ctrl+A recovery can leave a partial value selected incorrectly.
        assert keys == ("Control+A",)

    def type_text(self, text):
        self.types += 1
        self.value += ("H" if self.duplicate and self.types == 1 else "") + text

    def find(self, kind, name):
        if kind == "model row":
            return []
        if kind == "entry" and (re.search(name, "Search models") or re.search(name, self.value)):
            return [{"name": "Search models", "labels": ["Search models", self.value]}]
        return []

    def wait(self, kind, name, timeout=60):
        return self.find(kind, name)

    def fail(self, message):
        raise AssertionError(message)


def test_search_recovers_a_duplicated_first_character():
    window = SearchWindow()
    _search_models(window, "Haiku")
    assert window.value == "Haiku"
    assert window.types == 2
    assert window.clears == 1


def test_search_does_not_clear_a_correct_first_input():
    window = SearchWindow(duplicate=False)
    _search_models(window, "Haiku")
    assert window.value == "Haiku"
    assert window.types == 1
    assert window.clears == 0


def test_search_fails_without_retyping_if_clear_does_not_work():
    window = SearchWindow(clear_works=False)
    with pytest.raises(AssertionError, match="did not clear"):
        _search_models(window, "Haiku")
    assert window.types == 1
    assert window.clears == 1
