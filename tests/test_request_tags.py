"""Tests for the request-tags header helper shared by agent launchers."""

from __future__ import annotations

import json

from ucode.agents.request_tags import request_tags_header_value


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


class TestProjectTag:
    def test_project_alone_becomes_the_tag(self):
        assert json.loads(request_tags_header_value({"UG_PROJECT": "alpha"})) == {
            "project": "alpha"
        }

    def test_project_keeps_other_tags_and_replaces_a_user_project(self):
        env = {
            "AI_GATEWAY_REQUEST_TAGS": '{"team":"infra","project":"old"}',
            "UG_PROJECT": " alpha ",
        }
        assert json.loads(request_tags_header_value(env)) == {"team": "infra", "project": "alpha"}

    def test_value_stays_a_single_ascii_line(self):
        value = request_tags_header_value({"UG_PROJECT": "café"})
        assert value is not None and value.isascii() and "\n" not in value
        assert json.loads(value) == {"project": "café"}

    def test_invalid_user_tags_still_send_the_project(self, capsys):
        env = {"AI_GATEWAY_REQUEST_TAGS": "not json", "UG_PROJECT": "alpha"}
        assert json.loads(request_tags_header_value(env)) == {"project": "alpha"}
        assert "AI_GATEWAY_REQUEST_TAGS" in capsys.readouterr().err

    def test_blank_project_passes_user_tags_through_verbatim(self):
        env = {"AI_GATEWAY_REQUEST_TAGS": '{"b": 1, "a": 2}', "UG_PROJECT": "  "}
        assert request_tags_header_value(env) == '{"b": 1, "a": 2}'

    def test_multiline_project_is_ignored(self, capsys):
        assert request_tags_header_value({"UG_PROJECT": "a\nb"}) is None
        assert "UG_PROJECT" in capsys.readouterr().err
