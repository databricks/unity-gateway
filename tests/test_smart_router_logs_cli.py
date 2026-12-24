"""Tests for the `ug smart-router-logs` JSON reader."""

import hashlib
import html
import io
import json
import sys
import uuid

import pytest
from typer.testing import CliRunner

from ucode import cli
from ucode.smart_routing import routing, session_log

runner = CliRunner()


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    directory = tmp_path / "sessions"
    monkeypatch.setattr(session_log, "LOG_DIR", directory)
    return directory


def decision(model="selected", canonical_model=None, effort=None):
    return routing.RoutingDecision(
        model,
        "reason",
        ((model, "claude"), ("other", None)),
        "stable",
        reasoning_effort=effort,
        canonical_model=canonical_model,
    )


def write(payload, task="inspect parser"):
    session_log.append_decision("claude", payload, task, decision(), "requested", routing_ms=840)


@pytest.mark.parametrize("detail", [False, True])
def test_cowork_markdown_output_uses_utf8_and_a_portable_heading(log_dir, monkeypatch, detail):
    session_log.append_decision(
        "cowork",
        {"session_id": "s1"},
        "Read résumé 日本語 " + "x" * 180,
        decision(),
        "selected",
        routing_ms=840,
        display_model="Modèle 日本語",
        candidate_display_names={"selected": "Modèle 日本語"},
    )
    record = session_log.read_decisions("cowork", "s1")[0]
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="cp1252", errors="replace", write_through=True)
    with monkeypatch.context() as scoped:
        scoped.setattr(sys, "stdout", stream)
        cli.smart_router_logs_cmd(
            "s1", record["decision_id"][:8] if detail else None, "cowork", "markdown", None
        )
        stream.flush()
    output = buffer.getvalue().decode("utf-8")
    if detail:
        assert output.startswith("**Routing decision ")
        assert "###" not in output.splitlines()[0]
        assert "| Prompt preview |" in output
    assert "Read résumé 日本語" in output
    assert "Modèle 日本語" in output
    assert "…" in output and "�" not in output


def payload(session_id="s1", **extra):
    base = {"session_id": session_id, "tool_use_id": "tool1", "tool_input": {}}
    base.update(extra)
    return base


def read_overviews(session="s1"):
    result = runner.invoke(cli.app, ["smart-router-logs", "--session", session])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)["decisions"]


def test_overview_shape_and_order(log_dir):
    write(payload(), task="first task")
    write(payload(), task="second task")
    result = runner.invoke(cli.app, ["smart-router-logs", "--session", "s1"])
    assert result.exit_code == 0
    document = json.loads(result.output)
    assert document["v"] == 1
    overviews = document["decisions"]
    assert [o["preview"] for o in overviews] == ["first task", "second task"]
    assert set(overviews[0]) == {
        "decision_id",
        "at",
        "kind",
        "preview",
        "selected_model",
        "selected_model_display_name",
        "routing_ms",
    }
    assert overviews[0]["kind"] == "subagent"
    assert overviews[0]["selected_model"] == "selected"
    assert overviews[0]["routing_ms"] == 840
    assert uuid.UUID(hex=overviews[0]["decision_id"]).version == 4
    assert overviews[0]["at"] <= overviews[1]["at"]


@pytest.mark.parametrize("harness", ["claude", "codex", "cowork"])
@pytest.mark.parametrize(
    ("model", "display_name"),
    [
        ("anthropic-aigw-115121115116101109.097105.103108109045053045051", "system.ai.glm-5-3"),
        (
            "anthropic-aigw-115121115116101109.097105.103108109045053045051[1m]",
            "system.ai.glm-5-3[1m]",
        ),
        (
            "anthropic-aigw-1234567-system.ai.databricks-gpt-5-6-sol",
            "system.ai.databricks-gpt-5-6-sol",
        ),
        (
            "anthropic-aigw-12345678-system.ai.claude-sonnet[200k]",
            "system.ai.claude-sonnet[200k]",
        ),
        (
            "anthropic-aigw-109097105110.100101102097117108116.109121095109111100101108",
            "main.default.my_model",
        ),
        ("team.models.my_model[custom]", "team.models.my_model[custom]"),
        ("anthropic-aigw-999", "anthropic-aigw-999"),
        ("anthropic-aigw-12.097", "anthropic-aigw-12.097"),
        ("anthropic-aigw-255", "anthropic-aigw-255"),
    ],
)
def test_json_projects_decoded_names_without_changing_identity_or_history(
    log_dir, harness, model, display_name
):
    session_log.append_decision(
        harness,
        payload(),
        "inspect parser",
        decision(model),
        model,
        routing_ms=840,
        display_model="Profile label",
        candidate_display_names={model: "Profile label"},
    )
    options = [{"model": model, "harness": "claude"}]
    session_log.append_route_validation(
        harness,
        "s1",
        {
            "eligible_route_options": options,
            "ineligible_route_options": [{**options[0], "reason": "excluded_by_policy"}],
            "available_route_options": options,
            "validation_ms": 100,
        },
    )
    path = log_dir / f"{harness}-s1.jsonl"
    original = path.read_bytes()
    args = ["smart-router-logs", "--harness", harness, "--session", "s1"]
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    document = json.loads(result.output)
    [overview] = document["decisions"]
    assert overview["selected_model"] == model
    assert overview["selected_model_display_name"] == display_name
    [validation] = document["route_validations"]
    for key in ("eligible_route_options", "ineligible_route_options", "available_route_options"):
        [option] = validation[key]
        assert option["model"] == model
        assert option["display_name"] == display_name
    assert validation["ineligible_route_options"][0]["reason"] == "excluded_by_policy"
    result = runner.invoke(cli.app, [*args, "--decision", overview["decision_id"]])
    assert result.exit_code == 0, result.output
    detail = json.loads(result.output)["decision"]
    assert detail["selected_model"] == detail["requested_model"] == model
    assert detail["selected_model_display_name"] == display_name
    assert detail["display_model"] == "Profile label"
    assert detail["candidates"][0] == {
        "model": model,
        "harness": "claude",
        "display_model": "Profile label",
        "display_name": display_name,
    }
    assert path.read_bytes() == original


def test_empty_task_has_null_preview(log_dir):
    write(payload(), task="")
    (overview,) = read_overviews()
    assert overview["preview"] is None


def test_malformed_foreign_and_unknown_type_lines_skipped(log_dir):
    path = log_dir / "claude-s1.jsonl"
    log_dir.mkdir()
    write(payload(), task="kept")
    good = path.read_text()
    path.write_text(
        "not json\n"
        + "[" * 10_000
        + "]" * 10_000
        + "\n"
        + json.dumps({"v": 1})
        + "\n"
        + json.dumps({"v": 2, "type": "decision", "decision_id": "newer"})
        + "\n"
        + json.dumps({"v": 1, "type": "other", "decision_id": "future"})
        + "\n"
        + json.dumps([1, 2, 3])
        + "\n"
        + "\n"
        + good
    )
    overviews = read_overviews()
    assert len(overviews) == 1
    assert overviews[0]["preview"] == "kept"


def test_missing_session_returns_empty_list(log_dir):
    assert read_overviews(session="absent") == []


def test_unreadable_log_returns_error_envelope(log_dir):
    """A log that exists but cannot be read must not be reported as empty history."""
    (log_dir / "claude-s1.jsonl").mkdir(parents=True)
    result = runner.invoke(cli.app, ["smart-router-logs", "--session", "s1"])
    assert result.exit_code == 1
    document = json.loads(result.output)
    assert document["v"] == 1
    assert "cannot read session log at" in document["error"]
    assert "claude-s1.jsonl" in document["error"]


@pytest.mark.parametrize("harness", ["claude", "codex", "cowork"])
def test_decision_hit_returns_full_record(log_dir, harness):
    assignment = "Inspect the parser. " * 30 + "\nPrivate assignment footer."
    session_log.append_decision(
        harness, payload(), assignment, decision(), "requested", routing_ms=840
    )
    path = log_dir / f"{harness}-s1.jsonl"
    record = json.loads(path.read_text())
    result = runner.invoke(
        cli.app,
        [
            "smart-router-logs",
            "--harness",
            harness,
            "--session",
            "s1",
            "--decision",
            record["decision_id"],
        ],
    )
    assert result.exit_code == 0
    document = json.loads(result.output)
    assert document["v"] == 1
    projected = document["decision"]
    assert projected.pop("selected_model_display_name") == "selected"
    assert [candidate.pop("display_name") for candidate in projected["candidates"]] == [
        "selected",
        "other",
    ]
    assert projected == record
    assert json.loads(path.read_text()) == record
    assert record["routing_ms"] == 840
    assert record["requested_model"] == "requested"
    assert record["prompt"] == {
        "preview": assignment[:160] + "…",
        "sha256": hashlib.sha256(assignment.encode()).hexdigest(),
        "length": len(assignment),
    }
    assert "Private assignment footer" not in path.read_text()
    assert "Private assignment footer" not in result.output


def test_decision_miss_exits_1(log_dir):
    write(payload())
    result = runner.invoke(cli.app, ["smart-router-logs", "--session", "s1", "--decision", "nope"])
    assert result.exit_code == 1
    assert json.loads(result.output) == {"v": 1, "error": "decision not found"}


def lines_of(output):
    """Output lines with the box borders removed; every box line must be 77 characters."""
    lines = []
    for line in output.splitlines():
        if line.startswith(("┌", "└")):
            assert len(line) == 77
            continue
        if line.startswith("│ "):
            assert len(line) == 77 and line.endswith(" │")
            line = line[2:-2].rstrip()
        lines.append(line)
    return lines


def cells_of(line):
    """Table cells split on the fixed two-space column gap."""
    return [cell.strip() for cell in line.split("  ") if cell.strip()]


def write_codex(
    session_id="c1",
    task="inspect parser",
    model="system.ai.databricks-gpt-5-6-sol",
    canonical_model=None,
    effort=None,
):
    session_log.append_decision(
        "codex",
        payload(session_id),
        task,
        decision(model, canonical_model, effort=effort),
        "requested",
        routing_ms=1234,
    )


def table(*args):
    return runner.invoke(
        cli.app,
        ["smart-router-logs", "--session", "c1", "--harness", "codex", "--format", "table", *args],
    )


def test_harness_defaults_to_claude(log_dir):
    write_codex()
    assert read_overviews(session="c1") == []


def test_codex_harness_reads_codex_log_as_json(log_dir):
    write_codex()
    result = runner.invoke(cli.app, ["smart-router-logs", "--session", "c1", "--harness", "codex"])
    assert result.exit_code == 0
    assert [o["preview"] for o in json.loads(result.output)["decisions"]] == ["inspect parser"]


@pytest.mark.parametrize("detail", [False, True])
def test_codex_logs_fallback_reads_bound_history_while_off(log_dir, tmp_path, monkeypatch, detail):
    controls = tmp_path / "controls.json"
    controls.write_text('{"ENABLE_SUBAGENT_ROUTING":"0"}')
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))
    write_codex(task="current")
    write_codex(session_id="other", task="foreign")
    [record] = session_log.read_history("codex", "c1")
    before = {path.name: path.read_bytes() for path in log_dir.iterdir()}
    args = ["--decision", record["decision_id"][:8]] if detail else []
    result = table(*args)
    assert result.exit_code == 0, result.output
    assert "current" in result.output
    assert "foreign" not in result.output
    assert {path.name: path.read_bytes() for path in log_dir.iterdir()} == before
    assert controls.read_text() == '{"ENABLE_SUBAGENT_ROUTING":"0"}'


def test_codex_logs_fallback_rejects_another_sessions_detail(log_dir):
    write_codex(session_id="other")
    [record] = session_log.read_history("codex", "other")
    result = table("--decision", record["decision_id"][:8])
    assert result.exit_code == 1
    assert result.output == "error: decision not found\n"


def test_table_shows_header_and_row_with_the_canonical_model(log_dir):
    write_codex(canonical_model="gpt-5-6-sol")
    result = table()
    assert result.exit_code == 0
    lines = lines_of(result.output)
    assert lines[0] == "1 routed subagents this session (showing last 1)"
    assert lines[1] == ""
    assert lines[2].split() == ["ID", "WHEN", "TASK", "MODEL", "EFFORT", "ROUTING"]
    assert lines[-1] == "Show one: $smart-router logs --id <ID>"
    assert lines[3].split(maxsplit=3)[1:3] == ["just", "now"]
    assert "inspect parser" in lines[3]
    assert "gpt-5-6-sol" in lines[3]
    assert "system.ai" not in lines[3]
    assert "1234 ms" in lines[3]


def test_table_without_a_canonical_model_shows_the_recorded_model_unmodified(log_dir):
    write_codex(model="system.ai.gpt-5-6-sol")
    assert "system.ai.gpt-5-6-sol" in lines_of(table().output)[3]


def test_table_shows_the_recorded_routed_effort(log_dir):
    write_codex(effort="high")
    result = table()
    assert result.exit_code == 0
    lines = lines_of(result.output)
    header = cells_of(lines[2])
    row = cells_of(lines[3])
    assert row[header.index("EFFORT")] == "high"


def test_codex_table_and_detail_show_numeric_desktop_aliases_readably(log_dir):
    alias = "anthropic-aigw-115121115116101109.097105.103108109045053045051"
    session_log.append_decision(
        "codex", payload("c1"), "inspect parser", decision(alias), "requested", routing_ms=1234
    )
    record = json.loads((log_dir / "codex-c1.jsonl").read_text())

    listed = table()
    detail_output = detail(record["decision_id"])

    assert "system.ai.glm-5-3" in listed.output
    assert "anthropic-aigw-115121" not in listed.output
    assert "Selected Model:  system.ai.glm-5-3" in detail_output.output
    assert "● system.ai.glm-5-3  (selected)" in detail_output.output


def test_candidates_name_their_service_ids_while_selected_shows_the_canonical_model(log_dir):
    # Several services can resolve to one canonical model, so candidates must name the service.
    session_log.append_decision(
        "codex",
        payload("c1"),
        "inspect parser",
        routing.RoutingDecision(
            "main.default.leellyluna",
            "reason",
            (
                ("system.ai.gpt-6-sol", "codex"),
                ("system.ai.grok-4-7", "codex"),
                ("main.default.leellyluna", "codex"),
            ),
            "stable",
            canonical_model="gpt-6-luna",
        ),
        "requested",
        routing_ms=1234,
    )
    record = json.loads((log_dir / "codex-c1.jsonl").read_text())
    lines = lines_of(detail(record["decision_id"]).output)
    assert "Selected Model:  gpt-6-luna" in lines
    assert "Model Source:    main.default.leellyluna" in lines
    assert lines[-6:] == [
        "",
        "Candidates",
        "  ○ system.ai.gpt-6-sol",
        "  ○ system.ai.grok-4-7",
        "  ● main.default.leellyluna  (selected)",
        "Back to the list: $smart-router logs",
    ]


def test_codex_detail_omits_model_source_without_a_canonical_model(log_dir):
    write_codex(model="main.default.leellyluna")
    record = json.loads((log_dir / "codex-c1.jsonl").read_text())
    lines = lines_of(detail(record["decision_id"]).output)
    assert "Selected Model:  main.default.leellyluna" in lines
    assert not any(line.startswith("Model Source") for line in lines)


def test_codex_detail_omits_model_source_when_the_canonical_model_repeats_the_selection(log_dir):
    write_codex(model="main.default.leellyluna", canonical_model="main.default.leellyluna")
    record = json.loads((log_dir / "codex-c1.jsonl").read_text())
    lines = lines_of(detail(record["decision_id"]).output)
    assert "Selected Model:  main.default.leellyluna" in lines
    assert not any(line.startswith("Model Source") for line in lines)


def test_cowork_detail_omits_model_source_when_the_canonical_model_repeats_the_selection(log_dir):
    session_log.append_decision(
        "cowork",
        payload(),
        "inspect parser",
        decision("main.default.leellyluna", "main.default.leellyluna"),
        "requested",
        routing_ms=840,
    )
    record = json.loads((log_dir / "cowork-s1.jsonl").read_text())
    args = ["smart-router-logs", "--session", "s1", "--harness", "cowork", "--format", "markdown"]
    output = runner.invoke(cli.app, [*args, "--decision", record["decision_id"]]).output
    assert "| Selected Model | main.default.leellyluna |" in output
    assert "Model Source" not in output


def test_claude_decision_json_carries_model_source_only_when_the_canonical_name_differs(log_dir):
    session_log.append_decision(
        "claude",
        payload(),
        "inspect parser",
        decision("main.default.leellyluna", "gpt-6-luna"),
        "requested",
        routing_ms=840,
    )
    record = json.loads((log_dir / "claude-s1.jsonl").read_text())
    args = ["smart-router-logs", "--session", "s1", "--harness", "claude"]
    decision_json = json.loads(
        runner.invoke(cli.app, [*args, "--decision", record["decision_id"]]).output
    )["decision"]
    assert decision_json["selected_model_display_name"] == "gpt-6-luna"
    assert decision_json["selected_model_source"] == "main.default.leellyluna"
    session_log.append_decision(
        "claude",
        payload("s2"),
        "inspect parser",
        decision("main.default.leellyluna", None),
        "requested",
        routing_ms=840,
    )
    plain = json.loads((log_dir / "claude-s2.jsonl").read_text())
    plain_json = json.loads(
        runner.invoke(
            cli.app,
            [
                "smart-router-logs",
                "--session",
                "s2",
                "--harness",
                "claude",
                "--decision",
                plain["decision_id"],
            ],
        ).output
    )["decision"]
    assert "selected_model_source" not in plain_json


def test_cowork_markdown_list_and_detail_show_numeric_desktop_aliases(log_dir):
    alias = "anthropic-aigw-115121115116101109.097105.103108109045053045051"
    session_log.append_decision(
        "cowork", payload(), "inspect parser", decision(alias), "requested", routing_ms=840
    )
    record = json.loads((log_dir / "cowork-s1.jsonl").read_text())
    args = ["smart-router-logs", "--session", "s1", "--harness", "cowork", "--format", "markdown"]

    listed = runner.invoke(cli.app, args)
    detail_output = runner.invoke(cli.app, [*args, "--decision", record["decision_id"]])

    assert listed.exit_code == 0, listed.output
    assert "glm-5-3" in listed.output
    assert "anthropic-aigw-115121" not in listed.output
    assert detail_output.exit_code == 0, detail_output.output
    assert "glm-5-3" in detail_output.output
    assert "anthropic-aigw-115121" not in detail_output.output


@pytest.mark.parametrize(
    ("harness", "session"),
    [pytest.param("claude", "s1", id="claude-code"), pytest.param("codex", "c1", id="codex")],
)
@pytest.mark.parametrize(
    ("canonical_model", "shown"),
    [("sonnet-5", "sonnet-5"), (None, "system.ai.sonnet-5")],
)
def test_non_cowork_cli_names_the_canonical_model_not_the_catalog_display_label(
    log_dir, harness, session, canonical_model, shown
):
    model = "system.ai.sonnet-5"
    session_log.append_decision(
        harness,
        payload(session),
        "inspect parser",
        routing.RoutingDecision(
            model, "reason", ((model, harness),), "stable", canonical_model=canonical_model
        ),
        "requested",
        routing_ms=840,
        display_model="Claude Sonnet 5",
        candidate_display_names={model: "Claude Sonnet 5"},
    )
    record = json.loads((log_dir / f"{harness}-{session}.jsonl").read_text())
    args = [
        "smart-router-logs",
        "--session",
        session,
        "--harness",
        harness,
        "--format",
        "table",
    ]

    overview = runner.invoke(cli.app, args)
    detail_output = runner.invoke(cli.app, [*args, "--decision", record["decision_id"]])

    assert overview.exit_code == 0, overview.output
    assert shown in overview.output
    assert "Claude Sonnet 5" not in overview.output
    assert detail_output.exit_code == 0, detail_output.output
    assert f"Selected Model:  {shown}" in detail_output.output
    assert ("Model Source:" in detail_output.output) is (canonical_model is not None)
    assert "  ● system.ai.sonnet-5  (selected)" in detail_output.output
    assert "Claude Sonnet 5" not in detail_output.output


def test_table_caps_rows_and_truncates_task(log_dir):
    for index in range(25):
        write_codex(task=f"task {index} " + "x" * 200)
    result = table()
    lines = lines_of(result.output)
    assert lines[0] == "25 routed subagents this session (showing last 20)"
    assert len(lines) == 3 + 20 + 1
    assert "task 5 " in lines[3]
    assert "task 4 " not in result.output
    assert all("…" in line for line in lines[3:23])


def test_table_empty_message(log_dir):
    result = table()
    assert result.exit_code == 0
    assert result.output.splitlines() == [
        "┌" + "─" * 75 + "┐",
        "│ No routed subagents recorded this session yet." + " " * 27 + " │",
        "└" + "─" * 75 + "┘",
    ]


def test_table_error_is_one_plain_line(log_dir):
    (log_dir / "codex-c1.jsonl").mkdir(parents=True)
    result = table()
    assert result.exit_code == 1
    assert result.output.startswith("error: cannot read session log at ")
    assert len(result.output.splitlines()) == 1


def test_unknown_harness_rejected(log_dir):
    result = runner.invoke(cli.app, ["smart-router-logs", "--session", "s1", "--harness", "gemini"])
    assert result.exit_code == 1
    assert "unknown harness" in json.loads(result.output)["error"]


def test_table_has_id_column_and_hint(log_dir):
    write_codex()
    decision_id = json.loads((log_dir / "codex-c1.jsonl").read_text())["decision_id"]
    lines = lines_of(table().output)
    assert lines[3].split()[0] == decision_id[:8]
    assert lines[-1] == "Show one: $smart-router logs --id <ID>"


def detail(query):
    return table("--decision", query)


def test_detail_renders_all_fields_and_marks_selected(log_dir):
    session_log.append_decision(
        "codex",
        payload("c1", tool_input={"subagent_type": "explorer"}),
        "inspect parser",
        routing.RoutingDecision(
            "system.ai.databricks-gpt-5-6-sol",
            "Needs depth. " * 20,
            (("system.ai.databricks-gpt-5-6-sol", "codex"), ("system.ai.gpt-5-6-luna", "codex")),
            "stable",
            canonical_model="gpt-5-6-sol",
        ),
        "requested",
        routing_ms=1234,
    )
    record = json.loads((log_dir / "codex-c1.jsonl").read_text())
    result = detail(record["decision_id"])
    assert result.exit_code == 0
    lines = lines_of(result.output)
    assert lines[0] == f"Routing decision {record['decision_id'][:8]} · just now"
    assert lines[1] == ""
    assert lines[2] == "Prompt preview:  inspect parser"
    assert lines[3] == "Agent type:      explorer"
    assert lines[4] == "Selected Model:  gpt-5-6-sol"
    assert lines[5] == "Model Source:    system.ai.databricks-gpt-5-6-sol"
    assert lines[6] == "Routing time:    1.2s"
    assert lines[7].startswith("Rationale:       Needs depth. Needs depth.")
    assert all(line.startswith(" " * 17) for line in lines[8:10])
    assert lines[-5:] == [
        "",
        "Candidates",
        "  ● system.ai.databricks-gpt-5-6-sol  (selected)",
        "  ○ system.ai.gpt-5-6-luna",
        "Back to the list: $smart-router logs",
    ]


def test_detail_handles_missing_rationale_candidates_and_route_agent(log_dir):
    log_dir.mkdir()
    record = {
        "v": 1,
        "type": "decision",
        "decision_id": "abcd1234",
        "prompt": None,
        "original": {"subagent_type": "ug-smart-router:ucode-route-x"},
        "selected_model": "m",
        "routing_ms": 50,
        "rationale": "  ",
        "candidates": [],
    }
    (log_dir / "codex-c1.jsonl").write_text(json.dumps(record) + "\n")
    output = "\n".join(lines_of(detail("abcd1234").output))
    assert "Prompt preview:  (prompt not recorded)" in output
    assert "Agent type" not in output
    assert "Routing time:    0.1s" in output
    assert "Rationale:       No rationale returned." in output
    assert "Candidates" not in output
    assert output.endswith("\nBack to the list: $smart-router logs")


def valid_record(decision_id, **overrides):
    return {
        "v": 1,
        "type": "decision",
        "decision_id": decision_id,
        "at": 1.0,
        "prompt": {"preview": "p"},
        "original": {"subagent_type": None},
        "selected_model": "m",
        "routing_ms": 5,
        "rationale": None,
        "candidates": [],
        **overrides,
    }


def test_detail_rejects_record_the_claude_view_rejects(log_dir):
    log_dir.mkdir()
    bad = valid_record("abcd1234", prompt={"preview": 7})
    (log_dir / "codex-c1.jsonl").write_text(json.dumps(bad) + "\n")
    result = detail("abcd1234")
    assert result.exit_code == 1
    assert result.output == "error: Could not load this routing decision.\n"


def test_detail_prefix_matching(log_dir):
    log_dir.mkdir()
    ids = ["abcd1111" + "0" * 24, "abcd2222" + "0" * 24, "ffff3333" + "0" * 24]
    (log_dir / "codex-c1.jsonl").write_text(
        "".join(json.dumps(valid_record(i)) + "\n" for i in ids)
    )
    assert detail(ids[0]).exit_code == 0
    assert detail("ffff").exit_code == 0
    ambiguous = detail("abcd")
    assert ambiguous.exit_code == 1 and "ambiguous" in ambiguous.output
    short = detail("ab")
    assert short.exit_code == 1 and "at least 4" in short.output
    missing = detail("eeee")
    assert missing.exit_code == 1 and missing.output == "error: decision not found\n"
    assert len(missing.output.splitlines()) == 1


def test_json_decision_still_requires_exact_id(log_dir):
    write_codex()
    decision_id = json.loads((log_dir / "codex-c1.jsonl").read_text())["decision_id"]
    result = runner.invoke(
        cli.app,
        [
            "smart-router-logs",
            "--session",
            "c1",
            "--harness",
            "codex",
            "--decision",
            decision_id[:8],
        ],
    )
    assert result.exit_code == 1
    assert json.loads(result.output) == {"v": 1, "error": "decision not found"}


def test_markdown_list_and_detail_preserve_recorded_text_as_literal_content(log_dir):
    log_dir.mkdir()
    record = valid_record(
        "abcd1234",
        prompt={"preview": r"Read [plan](https://example.test) | <note> `x` and \path"},
        original={"subagent_type": "general-purpose"},
        selected_model="system.ai.m|_special_",
        rationale="Compare | <cost> & reliability.\nKeep [literal] text.",
        candidates=[{"model": "system.ai.m|_special_"}, {"model": "other"}],
    )
    (log_dir / "cowork-s1.jsonl").write_text(json.dumps(record) + "\n")
    args = ["smart-router-logs", "--harness", "cowork", "--session", "s1", "--format", "markdown"]
    listed = runner.invoke(cli.app, args)
    assert listed.exit_code == 0, listed.output
    assert "| ID | WHEN | TASK | MODEL | EFFORT | ROUTING |" in listed.output
    preview = r"Read [plan](https://example.test) | <note> `x` and \path"
    assert preview in html.unescape(listed.output)
    assert "system.ai.m|_special_" in html.unescape(listed.output)
    assert "Show one: `/smart-router logs --id <ID>`" in listed.output

    detail = runner.invoke(cli.app, [*args, "--decision", "abcd"])
    assert detail.exit_code == 0, detail.output
    assert "### Routing decision abcd1234" in detail.output
    assert f"| Prompt preview | {preview} |" in html.unescape(detail.output)
    assert "| Agent type | general-purpose |" in detail.output
    assert "| Selected Model | system.ai.m|_special_ |" in html.unescape(detail.output)
    assert "Compare | <cost> & reliability. Keep [literal] text." in html.unescape(detail.output)
    assert "- system.ai.m|_special_  (selected)" in html.unescape(detail.output)
    assert "- other" in detail.output
    missing = runner.invoke(cli.app, [*args, "--decision", "ffff"])
    assert missing.exit_code == 1
    assert "decision not found" in missing.output


def test_markdown_logs_do_not_create_latex_delimiters_in_recorded_text(log_dir):
    log_dir.mkdir()
    prompt = (
        r"Respect precedence (multiplication before addition). Read [a, b], keep $5 and \(x + 1\)."
    )
    record = valid_record(
        "abcd1234",
        prompt={"preview": prompt, "text": prompt},
        rationale=r"Selected baseline (same model), not $x_1$ or \[x + y\].",
    )
    (log_dir / "cowork-s1.jsonl").write_text(json.dumps(record) + "\n")
    args = ["smart-router-logs", "--harness", "cowork", "--session", "s1", "--format", "markdown"]
    for extra in ([], ["--decision", "abcd"]):
        result = runner.invoke(cli.app, [*args, *extra])
        assert result.exit_code == 0, result.output
        assert not any(token in result.output for token in (r"\(", r"\)", r"\[", r"\]", "$"))
        assert prompt in html.unescape(result.output)
        if extra:
            assert record["rationale"] in html.unescape(result.output)


def test_markdown_validation_keeps_model_reasons_and_omits_internal_diagnostics(log_dir):
    check = {
        "routing_disabled": True,
        "routing_unsupported_reason": "insufficient_eligible_options",
        "eligible_route_options": [{"model": "system.ai.allowed"}],
        "ineligible_route_options": [{"model": "m|blocked", "reason": "excluded_by_policy"}],
        "available_route_options": [{"model": "system.ai.available"}],
        "validation_ms": 120,
        "validation_diagnostics": "internal-request-details",
    }
    session_log.append_route_validation("cowork", "s1", check)
    [stored] = session_log.read_history("cowork", "s1")
    args = ["smart-router-logs", "--harness", "cowork", "--session", "s1", "--format", "markdown"]
    listed = runner.invoke(cli.app, args)
    assert listed.exit_code == 0, listed.output
    assert "Failed to enable smart routing." in listed.output
    assert stored["validation_id"][:8] in listed.output
    detail = runner.invoke(cli.app, [*args, "--decision", stored["validation_id"][:8]])
    assert detail.exit_code == 0, detail.output
    assert "| Reason | At least two supported models are required." in detail.output
    assert "| Validation Time | 0.1s |" in detail.output
    assert "- system.ai.allowed (eligible)" in detail.output
    assert "- m|blocked (ineligible): Excluded by routing policy" in html.unescape(detail.output)
    assert "**Supported models**\n\n- system.ai.available" in detail.output
    assert "internal-request-details" not in listed.output + detail.output


def test_table_lists_the_same_rows_as_the_claude_pane(log_dir):
    log_dir.mkdir()
    records = [
        valid_record("aaaa0001", prompt={"preview": "kept"}),
        valid_record("aaaa0002", prompt={"preview": 7}),
        valid_record("aaaa0003", at="soon"),
        valid_record("aaaa0004", routing_ms=None),
        valid_record("aaaa0005", selected_model=None),
        valid_record("", prompt={"preview": "no id"}),
        valid_record("aaaa0007", prompt={"preview": None}),
        valid_record("aaaa0008", prompt={"preview": "  "}),
    ]
    (log_dir / "codex-c1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    lines = lines_of(table().output)
    assert lines[0] == "3 routed subagents this session (showing last 3)"
    assert [line.split()[0] for line in lines[3:6]] == ["aaaa0001", "aaaa0007", "aaaa0008"]
    assert lines[4].count("(prompt not recorded)") == 1
    assert "(prompt not recorded)" not in lines[5]  # whitespace is truthy, as in the Claude pane


def test_detail_shows_placeholder_for_non_string_or_missing_preview(log_dir):
    log_dir.mkdir()
    (log_dir / "codex-c1.jsonl").write_text(
        json.dumps(valid_record("abcd1234", prompt={"preview": None})) + "\n"
    )
    assert "Prompt preview:  (prompt not recorded)" in lines_of(detail("abcd1234").output)


def test_terminal_escapes_never_reach_the_output(log_dir):
    log_dir.mkdir()
    esc = "\x1b[31mred\x1b]0;title\x07\x9b2J"
    record = valid_record(
        "abcd1234",
        prompt={"preview": esc + " task…"},
        original={"subagent_type": esc},
        selected_model="system.ai." + esc,
        rationale=esc + " because",
        candidates=[{"model": esc, "harness": "codex"}],
    )
    (log_dir / "codex-c1.jsonl").write_text(json.dumps(record) + "\n")
    for output in (table().output, detail("abcd1234").output):
        assert not any(ord(c) < 32 and c != "\n" or 0x7F <= ord(c) <= 0x9F for c in output)
        assert all(
            len(line) == 77 for line in output.splitlines() if line.startswith(("┌", "│", "└"))
        )
    assert "task…" in "\n".join(lines_of(detail("abcd1234").output))


def test_oversized_number_and_escaped_id_do_not_break_the_table(log_dir):
    log_dir.mkdir()
    records = [
        valid_record("aaaa0001"),
        valid_record("aaaa0002", at=10**400),
        valid_record("\x1b[31mevil-id"),
    ]
    (log_dir / "codex-c1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    result = table()
    assert result.exit_code == 0
    lines = lines_of(result.output)
    assert lines[0] == "2 routed subagents this session (showing last 2)"
    assert "\x1b" not in result.output


@pytest.mark.parametrize("from_stdin", [False, True])
@pytest.mark.parametrize(
    "check",
    [
        pytest.param(
            {
                "routing_disabled": True,
                "router_name": "stable",
                "routing_unsupported_reason": "insufficient_eligible_options",
                "eligible_route_options": [],
                "ineligible_route_options": [
                    {"model": "m", "harness": "claude", "reason": "model_not_in_recipe"}
                ],
                "available_route_options": [{"model": "a", "harness": "claude_code"}],
                "validation_ms": 120,
            },
            id="unsupported",
        ),
        pytest.param(
            {
                "routing_disabled": True,
                "router_name": "stable",
                "validation_failed": True,
                "validation_failure_reason": "Smart Router returned an error (HTTP 500)",
                "eligible_route_options": [],
                "ineligible_route_options": [],
                "available_route_options": [],
                "validation_ms": 90,
            },
            id="failed",
        ),
    ],
)
def test_record_route_validation_lists_it_beside_decisions(log_dir, tmp_path, check, from_stdin):
    write(payload())
    result_file = tmp_path / "env.validation.json"
    result_file.write_text(json.dumps(check))
    source = "-" if from_stdin else str(result_file)
    args = ["smart-router-logs", "--session", "s1", "--record-route-validation", source]
    recorded = runner.invoke(cli.app, args, input=json.dumps(check) if from_stdin else None)
    assert recorded.exit_code == 0, recorded.output
    assert json.loads(recorded.output) == {"v": 1}
    listed = runner.invoke(cli.app, ["smart-router-logs", "--session", "s1"])
    document = json.loads(listed.output)
    assert len(document["decisions"]) == 1
    [row] = document["route_validations"]
    assert row.pop("validation_id") and row.pop("at")
    for key in ("eligible_route_options", "ineligible_route_options", "available_route_options"):
        for option in row[key]:
            assert option.pop("display_name") == option["model"]
    assert row == {
        "v": session_log.SCHEMA_VERSION,
        "type": session_log.ROUTE_VALIDATION_TYPE,
        "harness": "claude",
        "session_id": "s1",
        "routing_unsupported_reason": None,
        "validation_failed": None,
        "validation_failure_reason": None,
        **check,
    }


def test_timeout_diagnostics_stay_out_of_user_facing_router_logs(log_dir):
    session_log.append_route_validation(
        "codex",
        "s1",
        {
            "routing_disabled": True,
            "validation_failed": True,
            "validation_failure_reason": "Smart Router didn't respond in time",
            "validation_diagnostics": "connect_dns_tcp=42ms, ttfb=4000ms+, request_id=test-id",
            "eligible_route_options": [],
            "ineligible_route_options": [],
            "available_route_options": [],
            "validation_ms": 4003,
        },
    )
    [stored] = session_log.read_history("codex", "s1")
    assert (
        stored["validation_diagnostics"] == "connect_dns_tcp=42ms, ttfb=4000ms+, request_id=test-id"
    )
    for output_format in ("json", "table"):
        result = runner.invoke(
            cli.app,
            [
                "smart-router-logs",
                "--session",
                "s1",
                "--harness",
                "codex",
                "--format",
                output_format,
            ],
        )
        assert result.exit_code == 0, result.output
        if output_format == "json":
            [row] = json.loads(result.output)["route_validations"]
            assert row["validation_failure_reason"] == "Smart Router didn't respond in time"
        assert "connect_dns_tcp" not in result.output
        assert "test-id" not in result.output
    detail = runner.invoke(
        cli.app,
        [
            "smart-router-logs",
            "--session",
            "s1",
            "--harness",
            "codex",
            "--format",
            "table",
            "--decision",
            stored["validation_id"],
        ],
    )
    assert detail.exit_code == 0, detail.output
    assert "Smart Router didn't respond in time" in detail.output
    assert "connect_dns_tcp" not in detail.output
    assert "test-id" not in detail.output


def test_codex_route_validation_is_listed_under_the_codex_harness_only(log_dir):
    session_log.append_route_validation(
        "codex",
        "s1",
        {
            "routing_disabled": True,
            "router_name": "stable",
            "available_route_options": [{"model": "gpt-5", "harness": "codex"}],
        },
    )
    listed = runner.invoke(cli.app, ["smart-router-logs", "--session", "s1", "--harness", "codex"])
    [row] = json.loads(listed.output)["route_validations"]
    assert (row["harness"], row["session_id"], row["router_name"]) == ("codex", "s1", "stable")
    claude = runner.invoke(cli.app, ["smart-router-logs", "--session", "s1"])
    assert json.loads(claude.output)["route_validations"] == []


@pytest.mark.parametrize("content", [None, "not json", "[]"])
def test_record_route_validation_reports_an_unreadable_result(log_dir, tmp_path, content):
    result_file = tmp_path / "env.validation.json"
    if content is not None:
        result_file.write_text(content)
    args = ["smart-router-logs", "--session", "s1", "--record-route-validation", str(result_file)]
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 1
    assert json.loads(result.output)["error"].startswith("cannot record route validation: ")
    assert not log_dir.exists()


STARTUP_UNSUPPORTED = {
    "routing_disabled": True,
    "router_name": "stable",
    "routing_unsupported_reason": "insufficient_eligible_options",
    "eligible_route_options": [],
    "ineligible_route_options": [],
    "available_route_options": [{"model": "gpt-5", "harness": "codex"}],
    "validation_ms": 120,
}
STARTUP_FAILED = {
    "routing_disabled": True,
    "router_name": "stable",
    "validation_failed": True,
    "validation_failure_reason": "Smart Router returned an error (HTTP 500)",
    "eligible_route_options": [],
    "ineligible_route_options": [],
    "available_route_options": [],
    "validation_ms": 90,
}
ROUTING_ON_UNSUPPORTED = {**STARTUP_UNSUPPORTED, "routing_disabled": False}


@pytest.mark.parametrize(
    ("check", "task"),
    [
        pytest.param(
            STARTUP_UNSUPPORTED, "Failed to enable smart routing.", id="startup-unsupported"
        ),
        pytest.param(STARTUP_FAILED, "Failed to validate smart routing.", id="startup-failed"),
        pytest.param(
            ROUTING_ON_UNSUPPORTED, "Warning: unsupported model list.", id="routing-on-unsupported"
        ),
    ],
)
def test_codex_validation_rows_list_in_the_table(log_dir, check, task):
    session_log.append_route_validation("codex", "s1", check)
    result = runner.invoke(
        cli.app, ["smart-router-logs", "--session", "s1", "--harness", "codex", "--format", "table"]
    )
    assert result.exit_code == 0, result.output
    # The task column truncates the fixed text, so a prefix identifies the row without
    # pinning the column widths.
    lines = lines_of(result.output)
    header = cells_of(lines[2])
    [row] = [cells_of(line) for line in lines[3:] if task[:11] in line]
    assert row[header.index("TASK")].startswith(task[:11])
    assert row[header.index("MODEL")] == "—"
    assert row[header.index("EFFORT")] == "—"
    assert row[header.index("ROUTING")] == f"{check['validation_ms']} ms"


@pytest.mark.parametrize(
    ("reason", "expected_reason"),
    [
        pytest.param(
            None, "Smart Routing does not support this agent's model list.", id="null-reason"
        ),
        pytest.param("harness_not_supported", "Harness not supported", id="reason-code"),
    ],
)
def test_codex_validation_detail_shows_models_and_reason(log_dir, reason, expected_reason):
    session_log.append_route_validation(
        "codex",
        "s1",
        {
            **STARTUP_UNSUPPORTED,
            "routing_unsupported_reason": reason,
            "eligible_route_options": [{"model": "system.ai.claude-sonnet", "harness": "claude"}],
            "ineligible_route_options": [
                {
                    "model": "system.ai.claude-haiku",
                    "harness": "claude",
                    "reason": "model_not_in_recipe",
                },
                {"model": "custom", "harness": "claude", "reason": None},
            ],
        },
    )
    [record] = session_log.read_records("codex", "s1", session_log.ROUTE_VALIDATION_TYPE)
    result = runner.invoke(
        cli.app,
        [
            "smart-router-logs",
            "--session",
            "s1",
            "--harness",
            "codex",
            "--format",
            "table",
            "--decision",
            record["validation_id"][:8],
        ],
    )
    assert result.exit_code == 0, result.output
    assert expected_reason in result.output
    for line in (
        "Validation Time: 0.1s",
        "✓ system.ai.claude-sonnet",
        "✗ system.ai.claude-haiku  Not available in Smart Router",
        "✗ custom  Not eligible for routing",
        "Supported models",
        "gpt-5",
    ):
        assert line in result.output
