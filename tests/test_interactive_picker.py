"""Tests for the streaming multi-select picker primitives."""

from __future__ import annotations

import pytest
import questionary

from tests.owners import TestOwner
from ucode.ui.interactive_picker import (
    _DESCRIPTION_PREVIEW_CHARS,
    CatalogChoice,
    StreamingInquirerControl,
    _description_footer_tokens,
    _description_preview,
    merge_new_choices,
)


@pytest.mark.owner(test_owner=TestOwner.XSH310)
def test_merge_new_choices_dedupes_by_value():
    # Streamed rows are deduped against what's already shown, by Choice value, so a row already
    # listed (e.g. from a fast up-front pass) isn't added twice.
    a = questionary.Choice(title="A", value="cat.sch.a")
    b = questionary.Choice(title="B", value="cat.sch.b")
    merged, added = merge_new_choices([a], [a, b])
    assert [c.value for c in merged] == ["cat.sch.a", "cat.sch.b"]
    assert added == 1


@pytest.mark.owner(test_owner=TestOwner.SUNISHSHETH2009)
def test_merge_new_choices_enriches_plain_row_without_losing_its_value():
    plain = questionary.Choice(title="cat-sch-a", value="cat-sch-a", checked=True)
    rich = CatalogChoice(
        "cat.sch.a",
        value="cat-sch-a",
        name="a",
        location="cat.sch",
        status="✓ Configured",
        checked=True,
        description="Full name: cat.sch.a",
    )
    merged, added = merge_new_choices([plain], [rich])
    assert merged == [rich]
    assert added == 0


class TestStreamingInquirerControl:
    """The picker must tolerate an empty or all-disabled choice list — it opens empty and streams
    rows in via the background loader, and additive pickers can show only already-configured rows.
    Stock InquirerControl raises in __init__/render for these; the subclass must not."""

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_tolerates_empty_choice_list(self):
        control = StreamingInquirerControl([], pointer="›", show_description=False)
        assert control.is_selection_valid() is True
        assert control._get_choice_tokens() == []

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_tolerates_all_disabled_choices(self):
        disabled = questionary.Choice(title="svc", value="svc", disabled="already configured")
        assert disabled.disabled
        control = StreamingInquirerControl([disabled], pointer="›", show_description=False)
        assert control.is_selection_valid() is True
        control._get_choice_tokens()  # must not raise


class TestDescriptionPreview:
    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_short_description_is_unchanged(self):
        assert _description_preview("Routes tickets.") == "Routes tickets."

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_at_the_limit_is_unchanged(self):
        text = "x" * _DESCRIPTION_PREVIEW_CHARS
        assert _description_preview(text) == text

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_long_description_is_clipped_with_an_ellipsis(self):
        preview = _description_preview("y" * (_DESCRIPTION_PREVIEW_CHARS + 50))
        assert len(preview) == _DESCRIPTION_PREVIEW_CHARS
        assert preview.endswith("…")


class TestDescriptionFooterTokens:
    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_leading_label_is_bold_and_body_follows(self):
        tokens = _description_footer_tokens("triage: Routes tickets.")
        assert tokens == [("bold", "triage: "), ("class:instruction", "Routes tickets.")]

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_without_a_label_the_whole_string_is_the_body(self):
        assert _description_footer_tokens("Routes tickets.") == [
            ("class:instruction", "Routes tickets.")
        ]

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_only_the_body_is_truncated(self):
        long_body = "z" * (_DESCRIPTION_PREVIEW_CHARS + 10)
        label_token, body_token = _description_footer_tokens(f"triage: {long_body}")
        assert label_token == ("bold", "triage: ")
        assert body_token == ("class:instruction", _description_preview(long_body))

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_newlines_and_whitespace_runs_collapse_to_single_spaces(self):
        assert _description_footer_tokens(
            "Routes tickets.\n\nSeverity from the body.\tEscalates."
        ) == [("class:instruction", "Routes tickets. Severity from the body. Escalates.")]
