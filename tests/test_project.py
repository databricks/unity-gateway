"""Tests for selecting the ``project`` request tag (``ucode.project``)."""

from __future__ import annotations

import json
import os

import pytest
from typer.testing import CliRunner

from ucode import project
from ucode.cli import _apply_launch_project, app


def _write_config(directory, text):
    path = directory / ".ug" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    return path


class TestResolveProject:
    def test_none_without_env_or_file(self, tmp_path):
        assert project.resolve_project({}, tmp_path) is None

    def test_nearest_ancestor_file_is_used(self, tmp_path):
        _write_config(tmp_path, 'project = "outer"\n')
        inner = _write_config(tmp_path / "repo", 'project = "inner"\n')
        nested = tmp_path / "repo" / "src" / "pkg"
        nested.mkdir(parents=True)
        selection = project.resolve_project({}, nested)
        assert selection == project.ProjectSelection("inner", "file", inner)

    def test_file_without_project_defers_to_a_parent(self, tmp_path):
        outer = _write_config(tmp_path, 'project = "outer"\n')
        _write_config(tmp_path / "repo", "other = 1\n")
        selection = project.resolve_project({}, tmp_path / "repo")
        assert selection is not None and (selection.name, selection.path) == ("outer", outer)

    def test_env_wins_over_file(self, tmp_path):
        _write_config(tmp_path, 'project = "from-file"\n')
        selection = project.resolve_project({"UG_PROJECT": " from-env "}, tmp_path)
        assert selection == project.ProjectSelection("from-env", "env")

    @pytest.mark.parametrize("text", ["project = [", "project = 3\n", 'project = ""\n'])
    def test_unusable_file_warns_and_is_skipped(self, tmp_path, capsys, text):
        _write_config(tmp_path, text)
        assert project.resolve_project({}, tmp_path) is None
        assert "config.toml" in capsys.readouterr().err

    def test_multiline_env_is_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            project.resolve_project({"UG_PROJECT": "a\nb"}, tmp_path)


class TestValidateProject:
    def test_any_project_without_a_published_list(self):
        assert project.validate_project(project.ProjectSelection("x", "env"), ()) is None

    def test_listed_project_is_accepted(self):
        assert project.validate_project(project.ProjectSelection("a", "env"), ("a", "b")) is None

    def test_unlisted_project_names_the_allowed_ones(self, tmp_path):
        selection = project.ProjectSelection("c", "file", tmp_path / ".ug" / "config.toml")
        error = project.validate_project(selection, ("a", "b"))
        assert error is not None
        assert "a, b" in error and str(selection.path) in error


class TestLaunchProject:
    def test_file_project_is_exported_with_the_published_list(self, tmp_path, monkeypatch):
        _write_config(tmp_path, 'project = "alpha"\n')
        monkeypatch.chdir(tmp_path)
        _apply_launch_project({"projects": ["alpha", "beta"]})
        assert os.environ["UG_PROJECT"] == "alpha"
        assert json.loads(os.environ["UG_AVAILABLE_PROJECTS"]) == ["alpha", "beta"]

    def test_unlisted_project_blocks_the_launch(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("UG_PROJECT", "gamma")
        with pytest.raises(RuntimeError, match="alpha"):
            _apply_launch_project({"projects": ["alpha"]})

    def test_no_managed_config_allows_any_project(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("UG_PROJECT", "anything")
        _apply_launch_project(None)
        assert os.environ["UG_PROJECT"] == "anything"
        assert json.loads(os.environ["UG_AVAILABLE_PROJECTS"]) == []


class TestProjectFlag:
    def test_flag_exports_ug_project(self, monkeypatch):
        monkeypatch.setenv("UG_PROJECT", "inherited")
        # `--help` still runs ug's root callback, the code under test, without launching.
        result = CliRunner().invoke(app, ["--project", " alpha ", "claude", "--help"])
        assert result.exit_code == 0, result.output
        assert os.environ["UG_PROJECT"] == "alpha"

    def test_blank_flag_is_rejected(self):
        result = CliRunner().invoke(app, ["--project", " ", "claude", "--help"])
        assert result.exit_code == 1
        assert "--project" in result.output
