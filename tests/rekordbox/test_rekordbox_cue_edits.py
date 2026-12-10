import json

import pytest
from test_rekordbox_db import FakeBackend, db_state

from cuebridge.services.rekordbox import cue_edits as ce
from cuebridge.services.rekordbox import db as rd


def state_with(cues):
    state = db_state()
    state["cues"] = [[c, k, ms, f"cue{n}"] for n, (c, k, ms) in enumerate(cues)]
    return state


@pytest.fixture
def lib(tmp_path, monkeypatch):
    folder = tmp_path / "Master"
    folder.mkdir()
    db = folder / "master.db"
    (folder / "master.db-wal").write_bytes(b"wal-bytes")
    (folder / "masterPlaylists6.xml").write_text("<playlists/>")
    monkeypatch.setenv("CUEBRIDGE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(rd, "rekordbox_running", lambda: False)
    backend = FakeBackend()
    db.write_text(json.dumps(state_with([("c1", 1, 1000), ("c1", 0, 5000), ("c1", 2, 9000), ("c2", 1, 0)])))
    return {"db": db, "backend": backend}


def snap(lib):
    return rd.read_snapshot(lib["db"], lib["backend"])


def cues_of(lib, content_id="c1"):
    return sorted((c.kind, c.position_ms) for c in snap(lib).cues if c.content_id == content_id)


def wanted(*edits, content_id="c1"):
    return [ce.TrackEdits(content_id, "A", "X", tuple(edits))]


def replanner(*edits, content_id="c1"):
    return lambda snapshot: ce.plan_edits(snapshot, wanted(*edits, content_id=content_id))


def run(lib, *edits, content_id="c1"):
    plan = ce.plan_edits(snap(lib), wanted(*edits, content_id=content_id))
    return ce.apply_edit_plan(plan, lib["db"], lib["backend"], replanner(*edits, content_id=content_id))


class TestPlanning:
    def test_each_edit_is_matched_to_the_cue_it_means(self, lib):
        plan = ce.plan_edits(snap(lib), wanted(
            ce.CueEdit(ce.MOVE, 1, 1500, 1000), ce.CueEdit(ce.REMOVE, 0, old_ms=5000), ce.CueEdit(ce.ADD, 3, 7000),
        ))

        (track,) = plan.tracks
        assert track.moves == (("cue0", 1, 1000, 1500),) and track.removes == (("cue1", 0, 5000),)
        assert track.adds == ((3, 7000),) and plan.refused == [] and plan.cue_count == 3

    @pytest.mark.parametrize("edit, why", [
        (ce.CueEdit(ce.ADD, 1, 2000), "already used"),  # hot cue A is taken
        (ce.CueEdit(ce.MOVE, 1, 1500, 999), "exactly once"),  # no cue there
        (ce.CueEdit(ce.REMOVE, 3, old_ms=1000), "exactly once"),
        (ce.CueEdit(ce.MOVE, 1, -5, 1000), "valid time"),
    ])
    def test_anything_unclear_refuses_the_whole_track(self, lib, edit, why):
        plan = ce.plan_edits(snap(lib), wanted(ce.CueEdit(ce.ADD, 3, 7000), edit))

        assert plan.tracks == [] and why in plan.refused[0][1]

    def test_a_loop_is_never_changed(self, lib):
        snapshot = snap(lib)
        loop = rd.DbCue("c1", 1, 1000, "cue0", out_ms=2000)
        looped = rd.DbSnapshot(snapshot.contents, snapshot.playlists, (loop,))

        plan = ce.plan_edits(looped, wanted(ce.CueEdit(ce.REMOVE, 1, old_ms=1000)))

        assert plan.tracks == [] and "loop" in plan.refused[0][1]

    def test_an_unknown_track_is_refused(self, lib):
        plan = ce.plan_edits(snap(lib), wanted(ce.CueEdit(ce.ADD, 3, 1), content_id="nope"))

        assert "isn't in the database" in plan.refused[0][1]


class TestApply:
    def test_cues_are_added_moved_and_removed_and_nothing_else_changes(self, lib):
        before_other = cues_of(lib, "c2")
        playlists = snap(lib).playlists

        result = run(lib, ce.CueEdit(ce.MOVE, 1, 1500, 1000), ce.CueEdit(ce.REMOVE, 0, old_ms=5000), ce.CueEdit(ce.ADD, 3, 7000))

        assert cues_of(lib) == [(1, 1500), (2, 9000), (3, 7000)]
        assert cues_of(lib, "c2") == before_other and snap(lib).playlists == playlists
        assert result.added == 3 and result.journal.is_file() and result.backup.exists()

    def test_nothing_is_written_if_the_database_changed_since_the_dry_run(self, lib):
        plan = ce.plan_edits(snap(lib), wanted(ce.CueEdit(ce.REMOVE, 0, old_ms=5000)))
        lib["db"].write_text(json.dumps(state_with([("c1", 1, 1000)])))  # the memory cue is gone now
        before = lib["db"].read_bytes()

        with pytest.raises(rd.DatabaseError, match="changed since"):
            ce.apply_edit_plan(plan, lib["db"], lib["backend"], replanner(ce.CueEdit(ce.REMOVE, 0, old_ms=5000)))

        assert lib["db"].read_bytes() == before

    def test_a_write_that_fails_part_way_puts_the_backup_back(self, lib):
        before = lib["db"].read_bytes()
        lib["backend"].commit_raises = True

        with pytest.raises(rd.DatabaseError, match="backup was put back"):
            run(lib, ce.CueEdit(ce.ADD, 3, 7000))

        assert lib["db"].read_bytes() == before

    def test_a_stray_change_found_on_read_back_is_reverted(self, lib):
        before = lib["db"].read_bytes()
        lib["backend"].tamper_cues = True

        with pytest.raises(rd.DatabaseError, match="Verification failed"):
            run(lib, ce.CueEdit(ce.ADD, 3, 7000))

        assert lib["db"].read_bytes() == before

    def test_it_refuses_while_rekordbox_is_running(self, lib, monkeypatch):
        monkeypatch.setattr(rd, "rekordbox_running", lambda: True)

        with pytest.raises(rd.DatabaseError):
            run(lib, ce.CueEdit(ce.ADD, 3, 7000))

        assert (1, 1000) in cues_of(lib)

    def test_an_empty_plan_is_refused(self, lib):
        with pytest.raises(rd.DatabaseError, match="no cue changes"):
            ce.apply_edit_plan(ce.EditPlan(), lib["db"], lib["backend"], lambda snapshot: ce.EditPlan())


class TestUndo:
    def test_the_track_goes_back_to_how_it_was(self, lib):
        original = cues_of(lib)
        result = run(lib, ce.CueEdit(ce.MOVE, 1, 1500, 1000), ce.CueEdit(ce.REMOVE, 0, old_ms=5000), ce.CueEdit(ce.ADD, 3, 7000))

        preview = ce.undo_cue_edits(result.journal, lib["backend"], dry_run=True)

        assert len(preview.removed) == 1 and cues_of(lib) != original
        undone = ce.undo_cue_edits(result.journal, lib["backend"])

        assert len(undone.removed) == 1 and cues_of(lib) == original

    def test_a_track_changed_since_is_left_alone(self, lib):
        result = run(lib, ce.CueEdit(ce.ADD, 3, 7000))
        state = json.loads(lib["db"].read_text())
        state["cues"].append(["c1", 6, 123, "later"])  # someone added a cue afterwards
        lib["db"].write_text(json.dumps(state))

        undone = ce.undo_cue_edits(result.journal, lib["backend"])

        assert undone.removed == [] and "changed since" in undone.skipped[0][1]
        assert (6, 123) in cues_of(lib)

    def test_it_refuses_while_rekordbox_is_running(self, lib, monkeypatch):
        result = run(lib, ce.CueEdit(ce.ADD, 3, 7000))
        monkeypatch.setattr(rd, "rekordbox_running", lambda: True)

        with pytest.raises(rd.DatabaseError):
            ce.undo_cue_edits(result.journal, lib["backend"])

        assert (3, 7000) in cues_of(lib)

    def test_a_journal_of_another_kind_is_refused(self, lib, tmp_path):
        other = tmp_path / "other.json"
        other.write_text(json.dumps({"kind": "cues"}))

        with pytest.raises(rd.DatabaseError, match="not a cue edit journal"):
            ce.undo_cue_edits(other, lib["backend"])
