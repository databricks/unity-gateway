"""Component checks for gateway authentication and the Open Code Review workflow."""

from __future__ import annotations

import base64
import importlib.util
import json
import re
import urllib.error
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).parent.parent
AUTH_PATH = ROOT / ".github" / "scripts" / "ug-review" / "auth.py"
SPEC = importlib.util.spec_from_file_location("ug_review_auth", AUTH_PATH)
assert SPEC is not None and SPEC.loader is not None
gateway_auth = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gateway_auth)
RECOMMENDATION_PATH = ROOT / ".github" / "scripts" / "ug-review" / "recommendation.py"
RECOMMENDATION_SPEC = importlib.util.spec_from_file_location(
    "ug_review_recommendation", RECOMMENDATION_PATH
)
assert RECOMMENDATION_SPEC is not None and RECOMMENDATION_SPEC.loader is not None
recommendation = importlib.util.module_from_spec(RECOMMENDATION_SPEC)
RECOMMENDATION_SPEC.loader.exec_module(recommendation)
COMPLETENESS_PATH = ROOT / ".github" / "scripts" / "ug-review" / "completeness.py"
COMPLETENESS_SPEC = importlib.util.spec_from_file_location(
    "ug_review_completeness", COMPLETENESS_PATH
)
assert COMPLETENESS_SPEC is not None and COMPLETENESS_SPEC.loader is not None
completeness = importlib.util.module_from_spec(COMPLETENESS_SPEC)
COMPLETENESS_SPEC.loader.exec_module(completeness)
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ug-review.yml"


def test_oauth_access_token_reuses_service_principal_exchange(monkeypatch):
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "client-id")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "client-secret")
    requests = []

    def urlopen(request, timeout):
        requests.append((request, timeout))
        return BytesIO(json.dumps({"access_token": "access-token"}).encode())

    monkeypatch.setattr(gateway_auth.urllib.request, "urlopen", urlopen)

    assert gateway_auth._oauth_access_token("https://example.databricks.com/") == "access-token"
    request, timeout = requests[0]
    assert request.full_url == "https://example.databricks.com/oidc/v1/token"
    assert request.method == "POST"
    assert request.get_header("Authorization") == (
        "Basic " + base64.b64encode(b"client-id:client-secret").decode()
    )
    assert request.data == b"grant_type=client_credentials&scope=all-apis"
    assert timeout == 60


@pytest.mark.parametrize(
    "payload",
    [{}, [], {"access_token": None}, {"access_token": ""}, {"access_token": "token\ninjected=1"}],
)
def test_oauth_rejects_missing_or_unsafe_tokens(monkeypatch, payload):
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "client-id")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(
        gateway_auth.urllib.request,
        "urlopen",
        lambda request, timeout: BytesIO(json.dumps(payload).encode()),
    )
    with pytest.raises(gateway_auth.GatewayAuthError, match="no valid access token"):
        gateway_auth._oauth_access_token("https://example.databricks.com")


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (urllib.error.URLError("unreachable"), "request failed"),
        (TimeoutError("timed out"), "request failed"),
        (json.JSONDecodeError("invalid", "", 0), "invalid JSON"),
        (
            urllib.error.HTTPError(
                "https://example.databricks.com", 401, "Unauthorized", {}, BytesIO(b"secret")
            ),
            "HTTP 401",
        ),
    ],
)
def test_oauth_failures_are_actionable_without_response_secrets(monkeypatch, failure, message):
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "client-id")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "client-secret")

    def urlopen(request, timeout):
        raise failure

    monkeypatch.setattr(gateway_auth.urllib.request, "urlopen", urlopen)
    with pytest.raises(gateway_auth.GatewayAuthError, match=message) as error:
        gateway_auth._oauth_access_token("https://example.databricks.com")
    assert "client-secret" not in str(error.value)
    assert "b'secret'" not in str(error.value)


def test_auth_masks_token_before_exporting_same_job_output(monkeypatch, tmp_path, capsys):
    output_path = tmp_path / "output"
    output_path.write_text("existing=value\n")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_path))
    monkeypatch.setenv("DATABRICKS_HOST", "https://example.databricks.com")
    monkeypatch.setattr(gateway_auth, "_oauth_access_token", lambda host: "access-token")

    assert gateway_auth.main() == 0
    assert capsys.readouterr().out == "::add-mask::access-token\n"
    assert output_path.read_text() == "existing=value\ntoken=access-token\n"


def test_auth_missing_configuration_fails_before_requesting_a_token(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    def unexpected_request(host):
        pytest.fail("No token should be minted without a destination for the output.")

    monkeypatch.setattr(gateway_auth, "_oauth_access_token", unexpected_request)
    assert gateway_auth.main() == 1
    assert "GITHUB_OUTPUT is missing" in capsys.readouterr().out


def test_workflow_keeps_authorized_comment_trusted_checkout_and_existing_credentials():
    workflow = WORKFLOW_PATH.read_text()
    assert "issue_comment:\n    types: [created]" in workflow
    assert "github.event.issue.pull_request &&" in workflow
    assert "github.event.comment.body == '/ug-review'" in workflow
    assert 'fromJSON(\'["MEMBER", "OWNER"]\')' in workflow
    assert "ref: ${{ github.event.repository.default_branch }}" in workflow
    assert "group: databricks-protected-runner-group" in workflow
    assert "cancel-in-progress: true" in workflow
    assert "${{ secrets.UG_CLI_REVIEW_BOT_SP_CLIENT_SECRET }}" in workflow
    assert "DATABRICKS_CLIENT_ID: 6476a5e7-7f32-4073-abc5-ee30bb7d0060" in workflow
    assert "contents: write" not in workflow
    assert "pull_request_target" not in workflow
    assert "github.event.pull_request.head.sha" not in workflow


def test_workflow_accepts_either_review_label_only_on_in_repo_pull_requests():
    workflow = WORKFLOW_PATH.read_text()
    assert "pull_request:\n    types: [labeled, ready_for_review]" in workflow
    assert "github.event_name == 'pull_request' &&" in workflow
    assert "github.event.pull_request.head.repo.full_name == github.repository &&" in workflow
    assert (
        "(github.event.action == 'labeled' &&\n"
        '              contains(fromJSON(\'["ug-review", "code-review"]\'), github.event.label.name)'
        in workflow
    )
    assert "github.event_name == 'issue_comment' &&" in workflow
    assert (
        "ug-review-${{ github.event.pull_request.number || github.event.issue.number }}" in workflow
    )
    assert "pr_number: ${{ steps.pr.outputs.number }}" in workflow
    assert "base_ref: ${{ steps.pr.outputs.base }}" in workflow
    assert "head_sha: ${{ steps.pr.outputs.head }}" in workflow


def _review_runs_on_pull_request_event(workflow: str, action: str, label, in_repo: bool) -> bool:
    text = (ROOT / ".github" / "workflows" / workflow).read_text().split("\n  review:\n", 1)[1]
    guard = re.search(r"if: >-\s*\$\{\{(.*?)\}\}", text, re.S)
    assert guard is not None
    expression = " ".join(guard[1].replace("&&", " and ").replace("||", " or ").split())
    event = SimpleNamespace(
        action=action,
        label=SimpleNamespace(name=label) if label else None,
        pull_request=SimpleNamespace(
            head=SimpleNamespace(
                repo=SimpleNamespace(full_name="databricks/unity-gateway" if in_repo else "x/fork")
            )
        ),
    )
    github = SimpleNamespace(
        event_name="pull_request", event=event, repository="databricks/unity-gateway"
    )
    # The guard uses only boolean operators, equality, contains, and fromJSON.
    return bool(
        eval(
            expression,
            {"__builtins__": {}},
            {
                "github": github,
                "contains": lambda items, value: value in items,
                "fromJSON": json.loads,
            },
        )
    )


@pytest.mark.parametrize("workflow", ["ug-review.yml", "polly-review.yml"])
@pytest.mark.parametrize(
    ("action", "label", "in_repo", "runs"),
    [
        ("ready_for_review", None, True, True),
        ("ready_for_review", None, False, False),
        ("labeled", "ug-review", True, True),
        ("labeled", "code-review", True, True),
        ("labeled", "code-review", False, False),
        ("labeled", "bug", True, False),
    ],
)
def test_pull_request_guard_runs_ready_for_review_and_review_labels_only_in_repo(
    workflow, action, label, in_repo, runs
):
    assert _review_runs_on_pull_request_event(workflow, action, label, in_repo) == runs


def test_workflow_uses_pinned_open_code_review_action_and_cli():
    workflow = WORKFLOW_PATH.read_text()
    assert "uses: alibaba/open-code-review@cf64e7080f600d507888a26785ad6a8b7a13ab6a\n" in workflow
    assert 'UG_REVIEW_OCR_VERSION: "1.12.0"' in workflow
    assert "ocr_version: ${{ env.UG_REVIEW_OCR_VERSION }}" in workflow
    assert "anthropics/claude-code-action" not in workflow
    assert all(
        re.fullmatch(r"[0-9a-f]{40}", ref)
        for ref in re.findall(r"uses: [\w.-]+/[\w.-]+@(\S+)", workflow)
    )
    assert 'upload_artifacts: "false"' in workflow
    assert "rule: .github/open-code-review/rules.json" in workflow
    rules = json.loads((ROOT / ".github" / "open-code-review" / "rules.json").read_text())
    assert "tests/**/*.py" in rules["include"]


def test_workflow_posts_findings_inline_and_drops_summary_only_when_nothing_was_routed():
    workflow = WORKFLOW_PATH.read_text()
    assert "route_severity_below" not in workflow
    step = workflow.split("      - name: Remove the summary comment\n", 1)[1].split(
        "\n      - name:", 1
    )[0]
    assert "steps.ocr.outputs.comments_failed == '0'" in step
    assert "steps.ocr.outputs.comments_routed == '0'" in step
    assert "<!-- ocr-summary-run:${process.env.REVIEW_RUN} -->" in step
    assert "github.rest.issues.deleteComment(args)" in step


def test_workflow_routes_review_through_gateway_with_service_principal_token():
    workflow = WORKFLOW_PATH.read_text()
    assert "llm_url: ${{ env.DATABRICKS_HOST }}/ai-gateway/anthropic\n" in workflow
    assert "llm_auth_token: ${{ steps.gateway-auth.outputs.token }}" in workflow
    assert "llm_auth_header: Authorization" in workflow
    assert 'llm_use_anthropic: "true"' in workflow
    assert "llm_model: ${{ env.GATEWAY_MODEL }}" in workflow
    assert '"thinking":{"type":"adaptive"}' in workflow
    assert "llm_extra_headers: x-databricks-use-coding-agent-mode=true" in workflow
    assert "UG_CI_REVIEW_MODEL" not in workflow
    assert "ANTHROPIC_" not in workflow


def test_workflow_uses_existing_authenticated_npm_proxy():
    workflow = WORKFLOW_PATH.read_text()
    assert "id-token: write" in workflow
    assert "jfrog/setup-jfrog-cli@279b1f629f43dd5bc658d8361ac4802a7ef8d2d5" in workflow
    assert "oidc-provider-name: github-actions" in workflow
    assert (
        "NPM_CONFIG_REGISTRY: https://databricks.jfrog.io/artifactory/api/npm/db-npm/" in workflow
    )
    assert "NPM_CONFIG_USERCONFIG: ${{ runner.temp }}/ug-review-package-config/.npmrc" in workflow
    assert "NPM_TOKEN: ${{ steps.jfrog.outputs.oidc-token }}" in workflow
    assert "umask 077" in workflow
    assert "//%s:_authToken=%s" in workflow
    assert (
        'if: always()\n        run: rm -f "$RUNNER_TEMP/ug-review-package-config/.npmrc"'
        in workflow
    )
    job_environment = workflow.split("    env:\n", 1)[1].split("    steps:\n", 1)[0]
    assert "${{ runner." not in job_environment
    assert "BUN_CONFIG_TOKEN" not in workflow
    assert "NODE_TLS_REJECT_UNAUTHORIZED" not in workflow
    assert "strict-ssl=false" not in workflow


def test_workflow_passes_trusted_rubric_as_background_and_checks_completeness():
    workflow = WORKFLOW_PATH.read_text()
    assert "cat AGENTS.md .github/ug-review-instructions.md" in workflow
    assert "path: .ug-review-trusted" in workflow
    assert "working-directory: .ug-review-trusted" in workflow
    assert "run: python3 .ug-review-trusted/.github/scripts/ug-review/auth.py" in workflow
    assert "background: ${{ steps.policy.outputs.background }}" in workflow
    copy = 'cp .github/scripts/ug-review/completeness.py "$RUNNER_TEMP/ug-completeness.py"'
    run = 'run: python3 "$RUNNER_TEMP/ug-completeness.py"'
    assert copy in workflow
    assert run in workflow
    assert workflow.index("working-directory: .ug-review-trusted") < workflow.index(copy)
    assert workflow.index(copy) < workflow.index("uses: alibaba/open-code-review@")
    assert workflow.index("uses: alibaba/open-code-review@") < workflow.index(run)
    assert not (AUTH_PATH.parent / "review.py").exists()


@pytest.mark.parametrize(
    "result_text",
    [None, "", '{"private-result-data":', "[]"],
    ids=["missing", "empty", "truncated", "non_object"],
)
def test_completeness_reports_invalid_result(monkeypatch, tmp_path, result_text):
    result = tmp_path / "result.json"
    if result_text is not None:
        result.write_text(result_text)
    monkeypatch.setattr(completeness, "RESULT_PATH", result)

    with pytest.raises(SystemExit) as failure:
        completeness.main()

    message = failure.value.code
    assert isinstance(message, str) and message.startswith("::error::")
    assert "workflow logs" in message
    assert "private-result-data" not in message


def _run_completeness(
    monkeypatch,
    tmp_path,
    stderr,
    *,
    status="complete",
    head="a" * 40,
    data_update=None,
    ocr_version="1.12.0",
):
    """Run the completeness script with private temporary input paths."""
    result = tmp_path / "result.json"
    data = {
        "status": status,
        "manifest": {"input": {"resolved_head": head}},
        "summary": {"files_reviewed": 2, "comments": 1, "total_tokens": 123},
    }
    if data_update is not None:
        data.update(data_update)
    result.write_text(json.dumps(data))
    log = tmp_path / "stderr.log"
    if stderr is not None:
        log.write_text(stderr)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("REVIEW_HEAD", "a" * 40)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("UG_REVIEW_OCR_VERSION", ocr_version)
    monkeypatch.setattr(completeness, "RESULT_PATH", result)
    monkeypatch.setattr(completeness, "STDERR_PATH", log)
    code = 0
    try:
        completeness.main()
    except SystemExit as error:
        code = error.code if isinstance(error.code, int) else 1
    diagnostic_path = tmp_path / "ug-review-filter-diagnostics.json"
    diagnostics = json.loads(diagnostic_path.read_text()) if diagnostic_path.exists() else None
    return code, diagnostics, summary.read_text() if summary.exists() else ""


@pytest.mark.parametrize(
    "stderr",
    [
        "[ocr] Review filter: failed to parse LLM response: unexpected end of JSON input, raw: \n",
        '[ocr] Review filter failed for group "example.py": request failed\n',
        "2026-12-18T08:00:00Z [ocr] Review filter: failed to parse LLM response\n",
        "\x1b[0m[ocr] Review filter failed: request_failed\n",
    ],
)
def test_completeness_rejects_filter_failures(monkeypatch, tmp_path, stderr):
    code, diagnostics, _ = _run_completeness(monkeypatch, tmp_path, stderr)
    assert code != 0
    assert diagnostics["filter_failed"] is True


def test_completeness_preserves_skipped_reviews_without_a_filter_log(monkeypatch, tmp_path):
    code, diagnostics, summary = _run_completeness(monkeypatch, tmp_path, None, status="skipped")
    assert code == 0
    assert diagnostics["status"] == "skipped"
    assert "Status: skipped" in summary
    assert diagnostics["complete"] is True
    assert diagnostics["filter_failed"] is False
    assert diagnostics["stderr_available"] is False


@pytest.mark.parametrize("ocr_version", ["1.12.1", ""])
def test_completeness_rejects_an_unverified_filter_contract(monkeypatch, tmp_path, ocr_version):
    code, diagnostics, _ = _run_completeness(monkeypatch, tmp_path, "", ocr_version=ocr_version)
    assert code != 0
    assert diagnostics["complete"] is False
    assert diagnostics["filter_contract_supported"] is False
    assert diagnostics["review_usage"]["total_tokens"] == 123


@pytest.mark.parametrize("manifest", [None, {"input": None}, [], {"input": []}])
def test_completeness_retains_diagnostics_for_invalid_manifest(monkeypatch, tmp_path, manifest):
    code, diagnostics, summary = _run_completeness(
        monkeypatch, tmp_path, "", data_update={"manifest": manifest}
    )
    assert code != 0
    assert diagnostics["complete"] is False
    assert diagnostics["head_matches"] is False
    assert diagnostics["review_usage"]["total_tokens"] == 123
    assert summary


@pytest.mark.parametrize(
    "stderr",
    [
        "[ocr] Review filter removed 0 comment(s) for group example.py\n",
        '[ocr] Review filter diagnostic: {"status":"complete","reason":"valid_filter_result",'
        '"stop_reason":"end_turn","removed":0}\n',
    ],
)
def test_completeness_accepts_valid_zero_removals(monkeypatch, tmp_path, stderr):
    code, diagnostics, _ = _run_completeness(monkeypatch, tmp_path, stderr)
    assert code == 0
    assert diagnostics["complete"] is True
    assert diagnostics["filter_failed"] is False


@pytest.mark.parametrize("prefix", ["2026-12-18T08:00:00Z ", "\x1b[0m"])
@pytest.mark.parametrize("failed", [False, True], ids=["valid_zero_removals", "failed"])
def test_completeness_recognizes_prefixed_diagnostics(monkeypatch, tmp_path, prefix, failed):
    response = {
        "status": "failed" if failed else "complete",
        "reason": "request_failed" if failed else "valid_filter_result",
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 11, "output_tokens": 16, "total_tokens": 27},
        "removed": 0,
    }
    code, diagnostics, _ = _run_completeness(
        monkeypatch,
        tmp_path,
        prefix + "[ocr] Review filter diagnostic: " + json.dumps(response) + "\n",
    )
    assert code == int(failed)
    assert diagnostics["filter_failed"] is failed
    assert diagnostics["filter_response_count"] == 1
    saved = diagnostics["filter_responses"][0]
    assert saved["status"] == response["status"]
    assert saved["stop_reason"] == "end_turn"
    assert saved["usage"]["total_tokens"] == 27
    assert saved["removed"] == 0


@pytest.mark.parametrize(
    ("stderr", "status", "head"),
    [
        (None, "complete", "a" * 40),
        ("[ocr] Review filter diagnostic: {\n", "complete", "a" * 40),
        ("[ocr] Review filter diagnostic: []\n", "complete", "a" * 40),
        (
            '[ocr] Review filter diagnostic: {"status":"complete","reason":[]}\n',
            "complete",
            "a" * 40,
        ),
        ("", "partial", "a" * 40),
        ("", "complete", "b" * 40),
    ],
)
def test_completeness_requires_usable_current_head_evidence(
    monkeypatch, tmp_path, stderr, status, head
):
    code, diagnostics, _ = _run_completeness(
        monkeypatch, tmp_path, stderr, status=status, head=head
    )
    assert code != 0
    assert diagnostics["complete"] is False


def test_completeness_retains_only_redacted_diagnostics(monkeypatch, tmp_path):
    private = "DO_NOT_RETAIN_PROVIDER_TEXT"
    response = {
        "status": "failed",
        "reason": "nonterminal_stop_reason",
        "stop_reason": "max_tokens",
        "usage": {"input_tokens": 11, "output_tokens": 16, "total_tokens": 27, "raw": private},
        "tools": [private],
        "text_bytes": 0,
        "thinking_bytes": 12,
        "error": private,
        "content": private,
    }
    code, diagnostics, summary = _run_completeness(
        monkeypatch, tmp_path, "[ocr] Review filter diagnostic: " + json.dumps(response) + "\n"
    )
    assert code != 0
    assert private not in summary
    assert private not in json.dumps(diagnostics)
    saved = diagnostics["filter_responses"][0]
    assert saved["stop_reason"] == "max_tokens"
    assert saved["usage"]["output_tokens"] == 16
    assert saved["usage"]["total_tokens"] == 27
    assert saved["tools"] == ["other"]
    assert diagnostics["review_usage"]["total_tokens"] == 123


@pytest.mark.parametrize(
    ("last_response", "expected_code"),
    [
        ('{"status":"complete","reason":"valid_filter_result"}', 0),
        ('{"status":"failed","reason":"request_failed"}', 1),
        ('{"status":"complete","reason":"unknown"}', 1),
        ("{", 1),
    ],
    ids=["valid", "failed", "unknown_reason", "malformed"],
)
def test_completeness_checks_responses_after_the_retention_limit(
    monkeypatch, tmp_path, last_response, expected_code
):
    line = (
        '[ocr] Review filter diagnostic: {"status":"complete","reason":"valid_filter_result",'
        '"stop_reason":"end_turn"}\n'
    )
    code, diagnostics, _ = _run_completeness(
        monkeypatch,
        tmp_path,
        line * 128 + "[ocr] Review filter diagnostic: " + last_response + "\n",
    )
    assert code == expected_code
    assert diagnostics["filter_failed"] is (expected_code != 0)
    assert diagnostics["diagnostic_overflow"] is True
    assert diagnostics["filter_response_count"] == 129
    assert len(diagnostics["filter_responses"]) == 128


def test_recommendation_steps_require_successful_completeness():
    workflow = WORKFLOW_PATH.read_text()
    for name in ("Derive the review recommendation", "Publish the review recommendation"):
        step = workflow.split(f"      - name: {name}\n", 1)[1].split("\n      - name:", 1)[0]
        assert "steps.completeness.outcome == 'success'" in step


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("RECOMMENDATION: APPROVE", "approve"),
        ("RECOMMENDATION: REJECT", "reject"),
        ("the verdict is RECOMMENDATION: APPROVE on this line", None),
        ("RECOMMENDATION: MAYBE", None),
    ],
)
def test_recommendation_marker_parses_only_on_its_own_line(text, expected):
    assert recommendation.parse_recommendation(text) == expected


def _recommendation_environment(monkeypatch, tmp_path, result, model_output):
    result_path = tmp_path / "ocr-result.json"
    result_path.write_text(json.dumps(result))
    output_path = tmp_path / "github-output"
    output_path.write_text("")
    body_path = tmp_path / "recommendation-body.md"
    monkeypatch.setenv("OCR_RESULT_PATH", str(result_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_path))
    monkeypatch.setenv("BODY_PATH", str(body_path))
    _set_changed_files(monkeypatch, tmp_path, [])
    monkeypatch.setenv("RECOMMENDATION_RUN", "run-1")
    monkeypatch.setenv("DATABRICKS_HOST", "https://example.databricks.com")
    monkeypatch.setenv("GATEWAY_TOKEN", "access-token")
    calls = []

    def request(host, token, model, briefs):
        calls.append((host, token, briefs))
        if isinstance(model_output, Exception):
            raise model_output
        return model_output

    monkeypatch.setattr(recommendation, "request_recommendation", request)
    return output_path, body_path, calls


def _set_changed_files(monkeypatch, tmp_path, files, truncated=False):
    path = tmp_path / "pr-files.json"
    path.write_text(json.dumps({"truncated": truncated, "files": files}))
    monkeypatch.setenv("PR_FILES_PATH", str(path))
    return path


def test_zero_finding_complete_review_approves_without_a_model_call(monkeypatch, tmp_path):
    output_path, body_path, calls = _recommendation_environment(
        monkeypatch,
        tmp_path,
        {"status": "complete", "summary": {"files_reviewed": 4}, "comments": []},
        AssertionError("A clean review must not request a recommendation."),
    )

    assert recommendation.main() == 0
    assert "recommendation=approve\n" in output_path.read_text()
    assert "**RECOMMENDATION: APPROVE**" in body_path.read_text()
    assert calls == []


def test_findings_reach_the_model_and_a_reject_marker_parses(monkeypatch, tmp_path):
    finding = {"path": "a.py", "start_line": 1, "end_line": 2, "severity": "high"}
    output_path, body_path, calls = _recommendation_environment(
        monkeypatch,
        tmp_path,
        {"status": "complete", "comments": [finding]},
        "RECOMMENDATION: REJECT\nREASONS:\n- drops user state\n",
    )

    assert recommendation.main() == 0
    assert "recommendation=reject\n" in output_path.read_text()
    body = body_path.read_text()
    assert "**RECOMMENDATION: REJECT**" in body
    assert "- drops user state" in body
    assert calls[0][2][0]["path"] == "a.py"


@pytest.mark.parametrize(
    "model_output",
    ["Looks fine to me overall.", recommendation.RecommendationError("gateway down")],
)
def test_unparseable_or_failed_model_output_gives_no_recommendation(
    monkeypatch, tmp_path, model_output
):
    finding = {"path": "a.py", "start_line": 1, "end_line": 1, "content": "nit"}
    output_path, body_path, _ = _recommendation_environment(
        monkeypatch, tmp_path, {"status": "complete", "comments": [finding]}, model_output
    )

    assert recommendation.main() == 0
    assert "recommendation=none\n" in output_path.read_text()
    body = body_path.read_text()
    assert "**No recommendation**" in body
    assert "ready-to-approve` label is removed" in body


def test_findings_with_warnings_do_not_recommend(monkeypatch, tmp_path):
    finding = {"path": "a.py", "start_line": 1, "end_line": 1, "content": "nit"}
    output_path, _, calls = _recommendation_environment(
        monkeypatch,
        tmp_path,
        {"status": "complete", "comments": [finding], "warnings": [{"Type": "review_limit"}]},
        AssertionError("A warned review must not reach the model."),
    )

    assert recommendation.main() == 0
    assert "recommendation=none\n" in output_path.read_text()
    assert calls == []


def test_truncation_keeps_the_most_severe_findings():
    comments = [
        {"path": f"f{i}.py", "start_line": 1, "end_line": 1, "severity": "low"}
        for i in range(recommendation.MAX_PROMPT_FINDINGS)
    ]
    comments.append({"path": "late.py", "start_line": 1, "end_line": 1, "severity": "critical"})

    briefs = recommendation.finding_briefs(comments)

    assert len(briefs) == recommendation.MAX_PROMPT_FINDINGS
    assert briefs[0]["path"] == "late.py"


def test_gateway_response_without_a_content_list_is_a_handled_failure(monkeypatch):
    monkeypatch.setattr(
        recommendation.urllib.request,
        "urlopen",
        lambda request, timeout: BytesIO(b'{"error": {"message": "denied"}}'),
    )

    with pytest.raises(recommendation.RecommendationError, match="no content list"):
        recommendation.request_recommendation("https://example.databricks.com", "t", "m", [])


def test_workflow_posts_recommendation_and_syncs_ready_to_approve_label():
    workflow = WORKFLOW_PATH.read_text()
    copy = 'cp .github/scripts/ug-review/recommendation.py "$RUNNER_TEMP/ug-recommendation.py"'
    run = 'run: python3 "$RUNNER_TEMP/ug-recommendation.py"'
    # The review action's checkout deletes .ug-review-trusted, so copy before it runs.
    assert workflow.index(copy) < workflow.index("alibaba/open-code-review@") < workflow.index(run)
    publish = workflow.split("      - name: Publish the review recommendation\n", 1)[1].split(
        "\n      - name:", 1
    )[0]
    assert "RECOMMENDATION_LABEL: ready-to-approve" in publish
    assert "updateComment" in publish
    assert "createComment" in publish
    assert "addLabels({ ...args, labels: [label] })" in publish
    assert "removeLabel({ ...args, name: label })" in publish


@pytest.mark.parametrize(
    "patch",
    [
        '+@app.command("frobnicate")\n',
        # A rename inside a multi-line decorator leaves the opener as context.
        "@@ -5717,7 +5717,7 @@\n"
        " @app.command(\n"
        '-    "codex",\n'
        '+    "codex2",\n'
        "     cls=_PromptAwareCommand,\n"
        " )\n",
        # A hunk that starts inside the decorator never shows the opener.
        "@@ -5719,7 +5719,8 @@\n"
        '     "codex",\n'
        "     cls=_PromptAwareCommand,\n"
        "+    hidden=True,\n"
        '     context_settings={"allow_extra_args": True},\n'
        " )\n",
        # A hunk that ends before the decorator's closing paren.
        "@@ -5718,6 +5718,7 @@\n"
        '     "codex",\n'
        "     cls=_PromptAwareCommand,\n"
        '-    rich_help_panel="Launch",\n',
        # A change that only touches a function body still gates the file.
        '+def status_cmd() -> None:\n+    """Show status."""\n',
        "   \n",
    ],
)
def test_any_cli_py_change_trips_the_command_surface_gate(patch):
    files = [{"filename": "src/ucode/cli.py", "patch": patch}]
    assert recommendation.cli_surface_changes(files) is True


def test_cli_surface_gate_fails_closed_on_a_withheld_patch():
    files = [{"filename": "src/ucode/cli.py", "patch": None}]
    assert recommendation.cli_surface_changes(files) is True


def test_cli_surface_gate_matches_a_renamed_surface_file():
    files = [
        {
            "filename": "src/ucode/cli_impl.py",
            "previous_filename": "src/ucode/cli.py",
            "patch": "+import typer\n",
        }
    ]
    assert recommendation.cli_surface_changes(files) is True


def test_cli_surface_ignores_other_files():
    files = [{"filename": "src/ucode/agents.py", "patch": '+@app.command("x")\n'}]
    assert recommendation.cli_surface_changes(files) is False


def test_command_surface_change_blocks_autoapproval_and_asks_for_human_review(
    monkeypatch, tmp_path
):
    output_path, body_path, calls = _recommendation_environment(
        monkeypatch,
        tmp_path,
        {"status": "complete", "summary": {"files_reviewed": 2}, "comments": []},
        AssertionError("A command-surface change must not reach or trust the model verdict."),
    )
    _set_changed_files(
        monkeypatch,
        tmp_path,
        [{"filename": "src/ucode/cli.py", "patch": '+@app.command("frobnicate")\n'}],
    )

    assert recommendation.main() == 0
    assert "recommendation=none\n" in output_path.read_text()
    body = body_path.read_text()
    assert "**No recommendation**" in body
    assert "needs human review" in body
    assert "ready-to-approve` label is removed" in body
    assert calls == []


def test_missing_changed_file_list_fails_closed(monkeypatch, tmp_path):
    output_path, body_path, calls = _recommendation_environment(
        monkeypatch,
        tmp_path,
        {"status": "complete", "summary": {"files_reviewed": 2}, "comments": []},
        AssertionError("A missing changed-file list must not reach the model."),
    )
    monkeypatch.setenv("PR_FILES_PATH", str(tmp_path / "missing.json"))

    assert recommendation.main() == 0
    assert "recommendation=none\n" in output_path.read_text()
    assert "**No recommendation**" in body_path.read_text()
    assert calls == []


def test_truncated_changed_file_list_fails_closed(monkeypatch, tmp_path):
    output_path, body_path, calls = _recommendation_environment(
        monkeypatch,
        tmp_path,
        {"status": "complete", "summary": {"files_reviewed": 2}, "comments": []},
        AssertionError("A truncated changed-file list must not reach the model."),
    )
    _set_changed_files(monkeypatch, tmp_path, [], truncated=True)

    assert recommendation.main() == 0
    assert "recommendation=none\n" in output_path.read_text()
    assert "**No recommendation**" in body_path.read_text()
    assert calls == []


def test_workflow_collects_changed_files_for_the_command_surface_gate():
    workflow = WORKFLOW_PATH.read_text()
    collect = workflow.split("      - name: Collect the pull request changed files\n", 1)[1].split(
        "\n      - name:", 1
    )[0]
    # The diff must be the reviewed commit's, not the PR's current state.
    assert "steps.pr.outputs.base" in collect
    assert "steps.pr.outputs.head" in collect
    assert "compareCommitsWithBasehead" in collect
    assert "listFiles" not in collect
    assert "previous_filename" in collect
    assert "truncated" in collect
    # A shared runner-host /tmp would let another PR's run overwrite the file.
    assert "RUNNER_TEMP}/ug-pr-files.json" in collect
    # A collection failure must not skip the review; the gate fails closed on
    # the missing file instead.
    assert "continue-on-error: true" in collect
    derive = workflow.split("      - name: Derive the review recommendation\n", 1)[1].split(
        "\n      - name:", 1
    )[0]
    assert "PR_FILES_PATH: ${{ runner.temp }}/ug-pr-files.json" in derive
    # The gate input exists before the recommendation runs, and both run on the
    # resolved PR rather than the (sometimes default-branch) workspace checkout.
    assert workflow.index("Collect the pull request changed files") < workflow.index(
        "Derive the review recommendation"
    )
    assert "if: steps.pr.outputs.head != ''" in collect
