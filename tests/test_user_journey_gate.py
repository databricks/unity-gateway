"""Focused tests for the LLM-backed user-journey CI gate."""

from __future__ import annotations

import importlib.util
import json
from io import BytesIO
from pathlib import Path

import pytest

from tests.owners import TestOwner

ROOT = Path(__file__).parent.parent
GATE_PATH = ROOT / ".github" / "scripts" / "user-journey-required" / "check.py"
SPEC = importlib.util.spec_from_file_location("user_journey_gate", GATE_PATH)
assert SPEC is not None and SPEC.loader is not None
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_diff_reserves_space_for_integration_coverage():
    files = [
        {"filename": "src/ucode/cli.py", "status": "modified", "patch": "+product\n" * 50_000},
        {
            "filename": "tests/integration/test_ug_new_journey.py",
            "status": "added",
            "patch": "+journey coverage",
        },
    ]

    diff = gate.build_diff(files)

    assert "test_ug_new_journey.py" in diff
    assert "+journey coverage" in diff
    assert len(diff.encode()) <= gate.MAX_DIFF_BYTES + 100


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('{"needs_test": true, "reason": "new configure flow"}', (True, "new configure flow")),
        (
            '```json\n{"needs_test": false, "reason": "internal refactor"}\n```',
            (False, "internal refactor"),
        ),
    ],
)
def test_parse_verdict(content, expected):
    assert gate.parse_verdict(content) == expected


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_parse_verdict_fails_closed_without_boolean():
    with pytest.raises(gate.GateError, match="boolean needs_test"):
        gate.parse_verdict('{"needs_test": "false", "reason": "trust me"}')


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_system_prompt_includes_trusted_test_policy():
    prompt = gate.build_system_prompt("Never use mocks in integration tests.")

    assert "<trusted_tests_policy>" in prompt
    assert "Never use mocks in integration tests." in prompt
    assert "do not exempt a newly introduced journey" in prompt


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_responses_request_uses_instructions_and_does_not_store_output():
    request = gate.build_responses_request(
        "system.ai.gpt-5-6-sol", "Review this diff", "Integration-test policy"
    )

    assert gate.RESPONSES_API_PATH.endswith("/responses")
    assert request["model"] == "system.ai.gpt-5-6-sol"
    assert request["input"] == "Review this diff"
    assert "Integration-test policy" in request["instructions"]
    assert request["store"] is False
    assert "messages" not in request


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_extract_response_text_ignores_reasoning_items():
    payload = {
        "output": [
            {"type": "reasoning", "content": [{"type": "output_text", "text": "hidden"}]},
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": '{"needs_test": false, "reason": "internal refactor"}',
                    }
                ],
            },
        ]
    }

    assert gate.extract_response_text(payload) == (
        '{"needs_test": false, "reason": "internal refactor"}'
    )


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_judge_posts_to_responses_api(monkeypatch):
    monkeypatch.setenv("DATABRICKS_HOST", "https://example.databricks.com")
    monkeypatch.setenv("DATABRICKS_BEARER", "token")
    monkeypatch.setenv("USER_JOURNEY_JUDGE_MODEL", "system.ai.gpt-5-6-sol")
    requests = []

    def urlopen(request, timeout):
        requests.append((request, timeout))
        return BytesIO(
            json.dumps(
                {
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": json.dumps(
                                        {"needs_test": False, "reason": "internal refactor"}
                                    ),
                                }
                            ],
                        }
                    ]
                }
            ).encode()
        )

    monkeypatch.setattr(gate.urllib.request, "urlopen", urlopen)

    assert gate._judge("Refactor", "diff", "policy") == (False, "internal refactor")
    request, timeout = requests[0]
    body = json.loads(request.data)
    assert request.full_url == "https://example.databricks.com/ai-gateway/codex/v1/responses"
    assert body["input"] == "Pull request title: Refactor\n\nDiff:\ndiff\n"
    assert timeout == 90


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_waiver_requires_exact_comment_by_allowlisted_admin():
    comments = [{"body": gate.WAIVER_COMMENT, "user": {"login": "rohita5l"}}]

    effective, reason = gate._waiver_status(comments, {"rohita5l", "lilly-luo"})

    assert effective is True
    assert "@rohita5l" in reason


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_waiver_rejects_comment_from_other_collaborator():
    comments = [{"body": gate.WAIVER_COMMENT, "user": {"login": "other-collaborator"}}]

    effective, reason = gate._waiver_status(comments, {"rohita5l", "lilly-luo"})

    assert effective is False
    assert "unauthorized" in reason


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_waiver_command_must_match_exactly():
    comments = [
        {"body": f"please {gate.WAIVER_COMMENT}", "user": {"login": "rohita5l"}},
        {"body": "skip it", "user": {"login": "lilly-luo"}},
    ]

    assert gate._waiver_status(comments, {"rohita5l", "lilly-luo"}) == (False, "")


EVALUATED = "a" * 40


def _gate_with_heads(monkeypatch, tmp_path, *heads, filename="README.md"):
    output = tmp_path / "github-output"
    output.touch()
    monkeypatch.setenv("REPO", "databricks/unity-gateway")
    monkeypatch.setenv("PR_NUMBER", "1")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    pulls = iter({"title": "Change", "head": {"sha": sha}} for sha in heads)
    files = [{"filename": filename, "status": "modified", "patch": "+change"}]

    def gh_json(path, paginate=False):
        if path.endswith("/files"):
            return files
        if path.endswith("/comments"):
            return []
        return next(pulls)

    monkeypatch.setattr(gate, "_gh_json", gh_json)
    return gate.main(), output.read_text()


@pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
def test_gate_records_the_head_its_diff_was_read_at(monkeypatch, tmp_path):
    assert _gate_with_heads(monkeypatch, tmp_path, EVALUATED, EVALUATED) == (
        0,
        f"sha={EVALUATED}\n",
    )


@pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
def test_gate_fails_without_a_verdict_sha_when_the_head_moves(monkeypatch, tmp_path, capsys):
    assert _gate_with_heads(monkeypatch, tmp_path, EVALUATED, "b" * 40) == (1, "")
    assert (
        "The PR head changed while its diff was read (aaaaaaa -> bbbbbbb)"
        in capsys.readouterr().out
    )


@pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
def test_gate_records_the_head_when_the_verdict_fails(monkeypatch, tmp_path):
    policy = tmp_path / "AGENTS.md"
    policy.write_text("policy")
    monkeypatch.setenv("TEST_POLICY_PATH", str(policy))
    monkeypatch.setenv("USER_JOURNEY_WAIVER_ADMINS", "rohita5l")
    monkeypatch.setattr(gate, "_judge", lambda title, diff, test_policy: (True, "new launch flow"))

    assert _gate_with_heads(
        monkeypatch, tmp_path, EVALUATED, EVALUATED, filename="src/ucode/cli.py"
    ) == (
        1,
        f"sha={EVALUATED}\n",
    )
