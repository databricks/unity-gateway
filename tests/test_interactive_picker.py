"""Tests for the streaming multi-select picker primitives."""

from __future__ import annotations

import pytest
import questionary
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from tests.conftest import metric_observations as observations
from ucode import metrics
from ucode.ui import interactive_picker
from ucode.ui.interactive_picker import (
    _DESCRIPTION_PREVIEW_CHARS,
    CatalogChoice,
    StreamingInquirerControl,
    _description_footer_tokens,
    _description_preview,
    merge_new_choices,
)


def test_merge_new_choices_dedupes_by_value():
    # Streamed rows are deduped against what's already shown, by Choice value, so a row already
    # listed (e.g. from a fast up-front pass) isn't added twice.
    a = questionary.Choice(title="A", value="cat.sch.a")
    b = questionary.Choice(title="B", value="cat.sch.b")
    merged, added = merge_new_choices([a], [a, b])
    assert [c.value for c in merged] == ["cat.sch.a", "cat.sch.b"]
    assert added == 1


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

    def test_tolerates_empty_choice_list(self):
        control = StreamingInquirerControl([], pointer="›", show_description=False)
        assert control.is_selection_valid() is True
        assert control._get_choice_tokens() == []

    def test_tolerates_all_disabled_choices(self):
        disabled = questionary.Choice(title="svc", value="svc", disabled="already configured")
        assert disabled.disabled
        control = StreamingInquirerControl([disabled], pointer="›", show_description=False)
        assert control.is_selection_valid() is True
        control._get_choice_tokens()  # must not raise


class TestDescriptionPreview:
    def test_short_description_is_unchanged(self):
        assert _description_preview("Routes tickets.") == "Routes tickets."

    def test_at_the_limit_is_unchanged(self):
        text = "x" * _DESCRIPTION_PREVIEW_CHARS
        assert _description_preview(text) == text

    def test_long_description_is_clipped_with_an_ellipsis(self):
        preview = _description_preview("y" * (_DESCRIPTION_PREVIEW_CHARS + 50))
        assert len(preview) == _DESCRIPTION_PREVIEW_CHARS
        assert preview.endswith("…")


class TestDescriptionFooterTokens:
    def test_leading_label_is_bold_and_body_follows(self):
        tokens = _description_footer_tokens("triage: Routes tickets.")
        assert tokens == [("bold", "triage: "), ("class:instruction", "Routes tickets.")]

    def test_without_a_label_the_whole_string_is_the_body(self):
        assert _description_footer_tokens("Routes tickets.") == [
            ("class:instruction", "Routes tickets.")
        ]

    def test_only_the_body_is_truncated(self):
        long_body = "z" * (_DESCRIPTION_PREVIEW_CHARS + 10)
        label_token, body_token = _description_footer_tokens(f"triage: {long_body}")
        assert label_token == ("bold", "triage: ")
        assert body_token == ("class:instruction", _description_preview(long_body))

    def test_newlines_and_whitespace_runs_collapse_to_single_spaces(self):
        assert _description_footer_tokens(
            "Routes tickets.\n\nSeverity from the body.\tEscalates."
        ) == [("class:instruction", "Routes tickets. Severity from the body. Escalates.")]


@pytest.mark.parametrize("interactive", [False, True])
def test_checkbox_input_labels_startup_and_configuration(
    metrics_recorder, monkeypatch, interactive
):
    monkeypatch.setattr(interactive_picker.sys.stdin, "isatty", lambda: interactive)
    metrics.start_agent("claude")
    with (
        create_pipe_input() as pipe,
        create_app_session(input=pipe, output=DummyOutput()),
        metrics.measure(metrics.AGENT_CONFIGURATION_DURATION_MS, interactive_wait=False) as labels,
    ):
        question = interactive_picker.scrolling_checkbox(
            "Services:",
            choices=[questionary.Choice("Service", value="service")],
            instruction="Space to toggle, Enter to save",
            style=interactive_picker.picker_style(),
        )
        assert labels["interactive_wait"] is False
        assert question.skip_if(True, default=[]).ask() == []
        assert labels["interactive_wait"] is False
        question.skip_if(False)
        pipe.send_text(" \r")
        assert question.ask() == ["service"]
    metrics.finish()
    for name in (metrics.AGENT_CONFIGURATION_DURATION_MS, metrics.UG_STARTUP_DURATION_MS):
        [(_, labels)] = observations(metrics_recorder, name)
        assert labels["interactive_wait"] is interactive
