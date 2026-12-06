"""Tests for skills_state.py — the downloaded-skill attribution manifest."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.owners import TestOwner
from ucode import config_io, skills_state
from ucode.skills_state import SkillInstall


def _install(
    base: Path,
    fqn: str,
    bundle_name: str,
    *,
    metastore_id: str = "metastore-1",
    skill_id: str = "skill-1",
) -> SkillInstall:
    dirs = tuple(
        str(base / family / bundle_name) for family in (".claude/skills", ".agents/skills")
    )
    return SkillInstall(
        fqn=fqn,
        bundle_name=bundle_name,
        workspace="https://example.databricks.com",
        scope="project",
        base=str(base),
        dirs=dirs,
        metastore_id=metastore_id,
        skill_id=skill_id,
        uc_update_time="2026-01-01T00:00:00Z",
    )


def _write_dirs(install: SkillInstall) -> None:
    for directory in install.dirs:
        Path(directory).mkdir(parents=True, exist_ok=True)
        (Path(directory) / "SKILL.md").write_text("bundle")


class TestReadWrite:
    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_record_round_trips(self, tmp_path):
        base = tmp_path / "proj"
        skills_state.record_downloads([_install(base, "main.default.triage", "triage")])

        records = skills_state.list_downloaded()
        assert len(records) == 1
        assert records[0]["fqn"] == "main.default.triage"
        assert records[0]["metastore_id"] == "metastore-1"
        assert records[0]["dirs"] == [
            str(base / ".claude/skills/triage"),
            str(base / ".agents/skills/triage"),
        ]
        assert "downloaded_at" in records[0]

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_missing_file_is_empty(self):
        assert skills_state.list_downloaded() == []

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_corrupt_file_is_quarantined_then_reads_empty(self, capsys):
        (config_io.APP_DIR / "skills.json").write_text("{ not json")

        assert skills_state.list_downloaded() == []

        assert list(config_io.APP_DIR.glob("skills.json.corrupt-*"))
        assert not (config_io.APP_DIR / "skills.json").exists()
        assert "Unreadable skills manifest" in capsys.readouterr().out

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_write_after_corruption_starts_fresh(self, tmp_path):
        (config_io.APP_DIR / "skills.json").write_text("{ not json")
        skills_state.list_downloaded()

        skills_state.record_downloads([_install(tmp_path, "main.default.triage", "triage")])

        assert [r["fqn"] for r in skills_state.list_downloaded()] == ["main.default.triage"]

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_unrecognized_version_reads_empty(self):
        (config_io.APP_DIR / "skills.json").write_text(
            json.dumps({"version": 999, "skill_downloads": [{"fqn": "a.b.c"}]})
        )
        assert skills_state.list_downloaded() == []

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_save_leaves_no_temp_files(self, tmp_path):
        skills_state.record_downloads([_install(tmp_path, "main.default.triage", "triage")])

        assert (config_io.APP_DIR / "skills.json").exists()
        assert not list(config_io.APP_DIR.glob(".skills.json.*"))

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_absent_uc_fields_are_omitted(self, tmp_path):
        install = SkillInstall(
            fqn="main.default.triage",
            bundle_name="triage",
            workspace="https://example.databricks.com",
            scope="user",
            base=str(tmp_path),
            dirs=(str(tmp_path / ".claude/skills/triage"),),
        )
        skills_state.record_downloads([install])

        record = skills_state.list_downloaded()[0]
        assert "metastore_id" not in record
        assert "skill_id" not in record


class TestQueries:
    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_attribution_for_dir(self, tmp_path):
        base = tmp_path / "proj"
        skills_state.record_downloads([_install(base, "main.default.triage", "triage")])

        assert skills_state.attribution_for_dir(base / ".claude/skills/triage")["fqn"] == (
            "main.default.triage"
        )
        assert skills_state.attribution_for_dir(base / ".claude/skills/other") is None

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_records_for_schema_filters_location_and_base(self, tmp_path):
        home, proj = tmp_path / "home", tmp_path / "proj"
        skills_state.record_downloads(
            [
                _install(home, "main.default.triage", "triage"),
                _install(proj, "main.default.triage", "triage"),
                _install(home, "ml.prod.pii", "pii"),
            ]
        )

        assert len(skills_state.records_for_schema("main.default")) == 2
        assert {r["base"] for r in skills_state.records_for_schema("main.default")} == {
            str(home),
            str(proj),
        }
        assert len(skills_state.records_for_schema("main.default", base=str(proj))) == 1
        assert skills_state.records_for_schema("ml.prod")[0]["fqn"] == "ml.prod.pii"

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_records_for_fqns_filters_by_exact_name_and_base(self, tmp_path):
        home, proj = tmp_path / "home", tmp_path / "proj"
        skills_state.record_downloads(
            [
                _install(home, "main.default.triage", "triage"),
                _install(proj, "main.default.triage", "triage"),
                _install(home, "ml.prod.pii", "pii"),
            ]
        )

        picked = skills_state.records_for_fqns({"main.default.triage", "ml.prod.pii"})
        assert {r["fqn"] for r in picked} == {"main.default.triage", "ml.prod.pii"}
        assert len(picked) == 3
        assert len(skills_state.records_for_fqns({"main.default.triage"}, base=str(proj))) == 1
        assert skills_state.records_for_fqns({"nope.nope.nope"}) == []

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_forget_drops_only_named_records(self, tmp_path):
        home = tmp_path / "home"
        keep = _install(home, "ml.prod.pii", "pii")
        drop = _install(home, "main.default.triage", "triage")
        skills_state.record_downloads([keep, drop])

        skills_state.forget([skills_state.records_for_schema("main.default")[0]])

        remaining = skills_state.list_downloaded()
        assert [r["fqn"] for r in remaining] == ["ml.prod.pii"]


class TestReconciliation:
    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_batch_collision_then_rename_preserves_new_owner(self, tmp_path):
        first = _install(tmp_path, "main.default.first", "shared")
        owner = _install(tmp_path, "main.default.owner", "shared", metastore_id="other")
        renamed = _install(tmp_path, "main.default.first", "renamed")
        _write_dirs(owner)
        _write_dirs(renamed)
        skills_state.record_downloads([first, owner, renamed])
        assert [record["fqn"] for record in skills_state.list_downloaded()] == [
            owner.fqn,
            renamed.fqn,
        ]
        assert all(Path(path).exists() for install in (owner, renamed) for path in install.dirs)

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_duplicate_owners_and_metastore_identity_are_preserved(self, tmp_path):
        old = _install(tmp_path, "main.default.first", "old")
        duplicate = _install(tmp_path, "main.default.first", "also-old")
        foreign = _install(tmp_path, "main.default.first", "foreign", metastore_id="other")
        replaced = _install(tmp_path, "main.default.replaced", "new")
        new = _install(tmp_path, "main.default.first", "new")
        for install in (old, duplicate, foreign, replaced):
            _write_dirs(install)
        skills_state._save(
            [skills_state._to_record(i) for i in (old, duplicate, foreign, replaced)]
        )
        skills_state.record_downloads([new])
        assert [record["bundle_name"] for record in skills_state.list_downloaded()] == [
            "foreign",
            "new",
        ]
        assert all(not Path(path).exists() for i in (old, duplicate) for path in i.dirs)
        assert all(Path(path).exists() for i in (foreign, new) for path in i.dirs)

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    @pytest.mark.parametrize(
        "invalid", [{"metastore_id": ["invalid"]}, {"base": None}, {"fqn": {}}]
    )
    def test_unhashable_identity_keeps_directory_collision_behavior(self, tmp_path, invalid):
        current = _install(tmp_path, "main.default.current", "shared")
        malformed = {
            **skills_state._to_record(current),
            **invalid,
            "dirs": [*current.dirs, None],
        }
        unrelated = {**malformed, "dirs": [str(tmp_path / "unrelated")]}
        skills_state._save([malformed, unrelated])
        _write_dirs(current)
        skills_state.record_downloads([current])
        records = skills_state.list_downloaded()
        assert records[0] == unrelated
        assert records[1]["metastore_id"] == "metastore-1"
        assert len(records) == 2
        assert all(Path(path).exists() for path in current.dirs)

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_re_download_same_name_keeps_single_record(self, tmp_path):
        base = tmp_path / "proj"
        first = _install(base, "main.default.triage", "triage")
        skills_state.record_downloads([first])
        skills_state.record_downloads([first])

        assert len(skills_state.list_downloaded()) == 1

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    @pytest.mark.parametrize("invalid_dirs", ["invalid", {"invalid": "ignored"}, 42])
    def test_rename_ignores_non_list_directories(self, tmp_path, monkeypatch, invalid_dirs):
        old = _install(tmp_path, "main.default.triage", "old")
        new = _install(tmp_path, "main.default.triage", "new")
        skills_state._save([{**skills_state._to_record(old), "dirs": invalid_dirs}])
        deleted = []
        monkeypatch.setattr(skills_state, "_delete_dirs", lambda dirs: deleted.extend(dirs))

        skills_state.record_downloads([new])

        assert deleted == []
        records = skills_state.list_downloaded()
        assert len(records) == 1
        assert records[0]["dirs"] == list(new.dirs)

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    @pytest.mark.parametrize(
        ("same_batch", "malformed_orphan"),
        [(False, False), (True, False), (False, True)],
        ids=["separate-batches", "same-batch", "malformed-orphan"],
    )
    def test_re_download_renamed_bundle_deletes_orphan(
        self, tmp_path, same_batch, malformed_orphan
    ):
        base = tmp_path / "proj"
        old = _install(base, "main.default.triage", "triage")
        new = _install(base, "main.default.triage", "triage-renamed")
        _write_dirs(old)
        _write_dirs(new)

        if same_batch:
            skills_state.record_downloads([old, new])
        else:
            skills_state.record_downloads([old])
            if malformed_orphan:
                records = skills_state.list_downloaded()
                records[0]["dirs"].append(None)
                skills_state._save(records)
            skills_state.record_downloads([new])

        records = skills_state.list_downloaded()
        assert len(records) == 1
        assert records[0]["bundle_name"] == "triage-renamed"
        assert all(not Path(path).exists() for path in old.dirs)
        assert all(Path(path).exists() for path in new.dirs)

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_target_dir_claimed_by_other_skill_drops_stale_record_keeps_files(self, tmp_path):
        base = tmp_path / "proj"
        existing = _install(base, "main.default.old", "shared", metastore_id="metastore-1")
        replacement = _install(base, "ml.prod.new", "shared", metastore_id="metastore-2")
        _write_dirs(existing)
        skills_state.record_downloads([existing])

        skills_state.record_downloads([replacement])

        records = skills_state.list_downloaded()
        assert [r["fqn"] for r in records] == ["ml.prod.new"]
        assert Path(existing.dirs[0]).exists()


class TestRemoveDownloads:
    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_deletes_dirs_and_drops_records(self, tmp_path):
        base = tmp_path / "proj"
        keep = _install(base, "ml.prod.pii", "pii")
        drop = _install(base, "main.default.triage", "triage")
        _write_dirs(keep)
        _write_dirs(drop)
        skills_state.record_downloads([keep, drop])

        skills_state.remove_downloads(skills_state.records_for_schema("main.default"))

        assert [r["fqn"] for r in skills_state.list_downloaded()] == ["ml.prod.pii"]
        assert not Path(drop.dirs[0]).exists()
        assert Path(keep.dirs[0]).exists()

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_empty_is_a_noop(self):
        skills_state.remove_downloads([])
        assert skills_state.list_downloaded() == []

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_symlinked_dir_is_unlinked_not_its_target(self, tmp_path):
        base = tmp_path / "proj"
        install = _install(base, "main.default.triage", "triage")
        target = tmp_path / "real-skill"
        target.mkdir()
        (target / "SKILL.md").write_text("bundle")
        link_dir = Path(install.dirs[0])
        link_dir.parent.mkdir(parents=True, exist_ok=True)
        link_dir.symlink_to(target)
        Path(install.dirs[1]).mkdir(parents=True, exist_ok=True)
        skills_state.record_downloads([install])

        skills_state.remove_downloads(skills_state.records_for_schema("main.default"))

        assert not link_dir.is_symlink() and not link_dir.exists()
        assert target.exists()
        assert skills_state.list_downloaded() == []

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_warns_on_undeletable_dir(self, tmp_path, monkeypatch):
        base = tmp_path / "proj"
        install = _install(base, "main.default.triage", "triage")
        _write_dirs(install)
        skills_state.record_downloads([install])

        def boom(path):
            raise OSError("permission denied")

        monkeypatch.setattr(skills_state.shutil, "rmtree", boom)
        warnings: list[str] = []
        monkeypatch.setattr(skills_state, "print_warning", warnings.append)

        skills_state.remove_downloads(skills_state.records_for_schema("main.default"))

        assert len(warnings) == 1
        assert install.dirs[0] in warnings[0]
        assert skills_state.list_downloaded() == []


class TestUpdateCheck:
    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_missing_reads_none(self):
        assert skills_state.last_update_check() is None

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_round_trips(self):
        when = datetime(2026, 9, 18, 17, 4, tzinfo=UTC)
        skills_state.set_last_update_check(when)
        assert skills_state.last_update_check() == when

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_malformed_reads_none(self):
        (config_io.APP_DIR / "skills.json").write_text(
            json.dumps({"version": 1, "last_update_check": "not-a-time"})
        )
        assert skills_state.last_update_check() is None

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_reads_subsecond_form(self):
        (config_io.APP_DIR / "skills.json").write_text(
            json.dumps({"version": 1, "last_update_check": "2026-09-18T17:04:25.400Z"})
        )
        assert skills_state.last_update_check() == datetime(
            2026, 9, 18, 17, 4, 25, 400000, tzinfo=UTC
        )

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_normalizes_non_utc_stamp_to_utc(self):
        when = datetime(2026, 9, 18, 22, 4, tzinfo=timezone(timedelta(hours=5)))
        skills_state.set_last_update_check(when)
        assert skills_state.last_update_check() == datetime(2026, 9, 18, 17, 4, tzinfo=UTC)

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_recording_downloads_preserves_stamp(self, tmp_path):
        when = datetime(2026, 9, 18, 17, 4, tzinfo=UTC)
        skills_state.set_last_update_check(when)

        skills_state.record_downloads([_install(tmp_path, "main.default.triage", "triage")])

        assert skills_state.last_update_check() == when

    @pytest.mark.owner(test_owner=TestOwner.XSH310)
    def test_stamping_preserves_downloads(self, tmp_path):
        skills_state.record_downloads([_install(tmp_path, "main.default.triage", "triage")])

        skills_state.set_last_update_check(datetime(2026, 9, 18, 17, 4, tzinfo=UTC))

        assert [r["fqn"] for r in skills_state.list_downloaded()] == ["main.default.triage"]
