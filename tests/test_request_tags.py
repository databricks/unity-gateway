"""Tests for the request-tags header helper shared by agent launchers."""

from __future__ import annotations

import json

from ucode.agents.request_tags import (
    merge_isaac_launch_request_tags,
    request_tags_header_value,
)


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


class TestMergeIsaacLaunchRequestTags:
    def test_merges_supported_keys_and_upgrades_default_isaac_source(self):
        base = '{"source":"isaac-cli","org":"eng"}'
        extras = json.dumps(
            {
                "isaac_launch_id": "launch-1",
                "isaac_session_template": "warm",
                "omnigent_origin": "automation",
                "omnigent_scheduled_task_id": "task-42",
                "service_tier": "flex",
                "source": "isaac-omni",
                "org": "other",
                "unlisted": "ignored",
            }
        )
        merged = merge_isaac_launch_request_tags(base, {"ISAAC_REQUEST_TAG_EXTRAS": extras})
        assert json.loads(merged) == {
            "source": "isaac-omni",
            "org": "eng",
            "isaac_launch_id": "launch-1",
            "isaac_session_template": "warm",
            "omnigent_origin": "automation",
            "omnigent_scheduled_task_id": "task-42",
            "service_tier": "flex",
        }

    def test_preserves_admin_source_and_existing_keys(self):
        base = '{"source":"admin","isaac_launch_id":"existing"}'
        extras = json.dumps(
            {
                "isaac_launch_id": "new-launch",
                "source": "isaac-omni",
                "omnigent_origin": "automation",
            }
        )
        merged = merge_isaac_launch_request_tags(base, {"ISAAC_REQUEST_TAG_EXTRAS": extras})
        assert json.loads(merged) == {
            "source": "admin",
            "isaac_launch_id": "existing",
            "omnigent_origin": "automation",
        }

    def test_leaves_header_unchanged_without_launch_id_or_on_invalid_json(self):
        base = '{"source":"isaac-cli"}'
        assert merge_isaac_launch_request_tags(base, {}) == base
        assert merge_isaac_launch_request_tags(base, {"ISAAC_REQUEST_TAG_EXTRAS": "{"}) == base
        assert (
            merge_isaac_launch_request_tags(
                base, {"ISAAC_REQUEST_TAG_EXTRAS": '{"source":"isaac-omni"}'}
            )
            == base
        )
        assert (
            merge_isaac_launch_request_tags(
                base, {"ISAAC_REQUEST_TAG_EXTRAS": '{"isaac_launch_id":"   "}'}
            )
            == base
        )
        non_string_base = '{"source":"isaac-cli","count":1}'
        assert (
            merge_isaac_launch_request_tags(
                non_string_base,
                {"ISAAC_REQUEST_TAG_EXTRAS": '{"isaac_launch_id":"launch-1"}'},
            )
            == non_string_base
        )
