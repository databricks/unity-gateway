"""CUJs for using opencode from scripts through installed ug."""

import pytest
from utils.evidence import FileTask
from utils.request_recorder import TuiRequestRecorder

pytestmark = [pytest.mark.live, pytest.mark.opencode]

# OpenCode's `databricks-openai` provider sends GPT models to the gateway's Responses route.
CODEX_RESPONSES_PATH = "/ai-gateway/codex/v1/responses"


def test_ug_opencode_headless_prompt_argument(live_session, workspace):
    """Scenario: configure opencode and submit a headless prompt via argument.

    Expected: the real agent completes a Read tool call on the fixture and its
    final text answer contains the unknown value, with exit code zero.
    """
    session = live_session
    task = FileTask(session)
    session.run(
        "configure",
        "--agents",
        "opencode",
        "--workspace",
        workspace,
        "--skip-validate",
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
    )

    # No --model: use the default the managed-free configure just discovered and wrote, matching
    # the real `ug configure` → `ug opencode` flow (and avoiding a bare model id ug forwards as-is).
    result = session.run(
        "opencode",
        "--",
        "run",
        "--format",
        "json",
        "--auto",
        task.prompt,
        timeout=180,
    )
    task.assert_headless_answer("opencode", result)


def _input_types(request):
    items = request.payload.get("input")
    return [item.get("type") for item in items if isinstance(item, dict)] if items else []


def test_ug_opencode_headless_gpt_model(live_session, workspace):
    """Scenario: configure opencode through a recording proxy in front of the workspace, then
    submit a headless prompt with a GPT model that configure listed for OpenCode.

    Expected: the real agent completes a Read tool call on the fixture and its final text
    answer contains the unknown value, with exit code zero. Every request on the gateway's
    Responses route gets a non-empty HTTP 200, at least one request for the chosen model
    returns the tool result as a `function_call_output` input item, and any other model on
    that route is one configure listed for OpenCode's GPT provider. Request counts and order
    are not checked.
    """
    session = live_session
    task = FileTask(session)
    with TuiRequestRecorder(workspace) as recorder:
        session.run(
            "configure",
            "--agents",
            "opencode",
            "--workspace",
            recorder.url,
            "--skip-validate",
            "--skip-upgrade",
            "--disable-databricks-ai-tools",
            timeout=180,
        )
        model = session.model_for_explicit_case("opencode")
        listed = (session.workspace_state().get("opencode_models") or {}).get("openai") or []
        checkpoint = recorder.checkpoint()
        result = None
        try:
            result = session.run(
                "opencode",
                "--model",
                model,
                "--",
                "run",
                "--format",
                "json",
                "--auto",
                task.prompt,
                timeout=180,
            )
        finally:
            requests = [
                request
                for request in recorder.requests_after(checkpoint)
                if request.method == "POST" and request.path == CODEX_RESPONSES_PATH
            ]
            # After a timeout or a nonzero exit, record what was sent without waiting for
            # responses, so the wait cannot hide the failure.
            responses = [
                recorder.response_for(request, timeout=60) if result is not None else None
                for request in requests
            ]
            session.record(
                "opencode-responses-requests.json",
                [
                    {
                        "sequence": request.sequence,
                        "model": request.payload.get("model"),
                        "input_types": _input_types(request),
                        "status": response.status_code if response is not None else None,
                        "response_bytes": len(response.body) if response is not None else None,
                    }
                    for request, response in zip(requests, responses, strict=True)
                ],
            )
        exchanges = [(request, recorder.response_for(request, timeout=60)) for request in requests]

    task.assert_headless_answer("opencode", result)
    assert exchanges, "OpenCode sent no request to the gateway's Responses route"
    for request, response in exchanges:
        assert response.status_code == 200, {
            "sequence": request.sequence,
            "model": request.payload.get("model"),
            "status": response.status_code,
            "body": session.redact(response.body[:2000].decode("utf-8", errors="replace")),
        }
        assert response.body, f"Response to request {request.sequence} was empty"
        # OpenCode may send side calls, such as a title, on another model of the same provider.
        assert request.payload.get("model") in {model, *listed}, request.payload.get("model")
    # The turn after a tool call sends its output back; these issues report that turn failing:
    # https://github.com/databricks/unity-gateway/issues/85
    # https://github.com/databricks/unity-gateway/issues/99
    assert any(
        request.payload.get("model") == model and "function_call_output" in _input_types(request)
        for request, _ in exchanges
    ), "No request for the chosen model returned the Read result to the model"
