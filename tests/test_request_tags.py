"""Tests for the request-tags header helper shared by agent launchers."""

from __future__ import annotations

import json

import pytest

from ucode.agents.request_tags import request_tags_header_value, with_isaac_launch_tags


class TestRequestTagsHeaderValue:
    def test_returns_stripped_value_from_explicit_env(self):
        env = {"AI_GATEWAY_REQUEST_TAGS": '  {"source":"my-app"}  '}
        assert request_tags_header_value(env) == '{"source":"my-app"}'

    def test_returns_none_when_absent(self):
        assert request_tags_header_value({}) is None

    def test_returns_none_when_blank(self):
        assert request_tags_header_value({"AI_GATEWAY_REQUEST_TAGS": "   "}) is None

    def test_reads_process_environment_by_default(self, monkeypatch):
        monkeypatch.setenv("AI_GATEWAY_REQUEST_TAGS", '{"source":"my-app"}')
        assert request_tags_header_value() == '{"source":"my-app"}'

    def test_process_environment_unset_returns_none(self, monkeypatch):
        monkeypatch.delenv("AI_GATEWAY_REQUEST_TAGS", raising=False)
        assert request_tags_header_value() is None

    def test_skips_and_warns_on_embedded_newline(self, capsys):
        pretty_json = '{\n  "source": "my-app"\n}'
        assert request_tags_header_value({"AI_GATEWAY_REQUEST_TAGS": pretty_json}) is None
        err = capsys.readouterr().err
        assert "AI_GATEWAY_REQUEST_TAGS" in err
        assert "line breaks" in err

    def test_skips_and_warns_on_carriage_return(self, capsys):
        value = '{"a":"b"}\r{"c":"d"}'
        assert request_tags_header_value({"AI_GATEWAY_REQUEST_TAGS": value}) is None
        assert "AI_GATEWAY_REQUEST_TAGS" in capsys.readouterr().err

    def test_skips_and_warns_on_invalid_json(self, capsys):
        value = '{"a":"b"'
        assert request_tags_header_value({"AI_GATEWAY_REQUEST_TAGS": value}) is None
        assert "AI_GATEWAY_REQUEST_TAGS" in capsys.readouterr().err

    def test_skips_and_warns_on_non_object_json(self, capsys):
        value = '"A string!"'
        assert request_tags_header_value({"AI_GATEWAY_REQUEST_TAGS": value}) is None
        assert "AI_GATEWAY_REQUEST_TAGS" in capsys.readouterr().err


LAUNCH = json.dumps(
    {
        "isaac_launch_id": "launch-1",
        "isaac_session_template": "fork",
        "omnigent_origin": "automation",
        "omnigent_scheduled_task_id": "task-1",
        "source": "isaac-omni",
        "team": "caller",
    }
)


class TestWithIsaacLaunchTags:
    def test_adds_launch_attribution(self):
        merged = json.loads(with_isaac_launch_tags('{"source":"isaac-cli"}', LAUNCH))
        assert merged == {
            "source": "isaac-omni",
            "isaac_launch_id": "launch-1",
            "isaac_session_template": "fork",
            "omnigent_origin": "automation",
            "omnigent_scheduled_task_id": "task-1",
        }

    def test_keeps_managed_values(self):
        value = '{"source":"admin","isaac_launch_id":"admin-id"}'
        merged = json.loads(with_isaac_launch_tags(value, LAUNCH))
        assert merged["source"] == "admin"
        assert merged["isaac_launch_id"] == "admin-id"
        assert merged["omnigent_scheduled_task_id"] == "task-1"

    @pytest.mark.parametrize("launch_id", ["café", "\\u00e9", "\\ud800"])
    def test_result_is_ascii(self, launch_id):
        # Codex drops a header carrying non-ASCII bytes, and a lone surrogate can't be encoded.
        merged = with_isaac_launch_tags(
            '{"source":"isaac-cli"}', f'{{"isaac_launch_id":"{launch_id}"}}'
        )
        assert merged.isascii()
        assert json.loads(merged)["isaac_launch_id"] == json.loads(f'"{launch_id}"')

    def test_skips_non_string_fields(self):
        merged = with_isaac_launch_tags(
            '{"source":"isaac-cli"}', '{"isaac_launch_id":"x","omnigent_origin":7}'
        )
        assert json.loads(merged) == {"source": "isaac-cli", "isaac_launch_id": "x"}

    @pytest.mark.parametrize(
        ("value", "extras"),
        [
            ('{"source":"isaac-cli"}', None),
            ('{"source":"isaac-cli"}', ""),
            ('{"source":"isaac-cli"}', "not json"),
            ('{"source":"isaac-cli"}', '["launch-1"]'),
            ('{"source":"isaac-cli"}', '{"isaac_launch_id":"  ","source":"isaac-omni"}'),
            ('{"source":"isaac-cli"}', '{"isaac_launch_id":7}'),
            ("not json", LAUNCH),
            ('["isaac-cli"]', LAUNCH),
            ('{"source":"isaac-cli","n":1}', LAUNCH),
            (
                '{"isaac_launch_id":"a","isaac_session_template":"b","omnigent_origin":"c",'
                '"omnigent_scheduled_task_id":"d","source":"admin"}',
                LAUNCH,
            ),
        ],
    )
    def test_leaves_value_unchanged(self, value, extras):
        assert with_isaac_launch_tags(value, extras) == value
