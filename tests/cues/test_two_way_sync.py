import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from test_two_way_report import at, wav

from cuebridge import mcp_server as server
from cuebridge.services.cues.sync_record import load_records, record_path
from cuebridge.services.rekordbox import db as rd
from cuebridge.services.serato import sync as serato_sync
from cuebridge.services.serato.tags import read_cue_slots


def rewrite_serato(tmp_path, name, *cues):
    wav(tmp_path, *cues, name=name)  # same path: replaces the file


@pytest.fixture
def lib(tmp_path, monkeypatch):
    from test_rekordbox_db import FakeBackend  # imported late: its folder joins the path after this one is collected

    monkeypatch.setenv("CUEBRIDGE_HOME", str(tmp_path / "home"))
    server.reset_state()
    names = {"c1": "one.wav", "c2": "two.wav", "c3": "three.wav", "c4": "four.wav", "c5": "five.wav"}
    paths = {
        "c1": wav(tmp_path, at(0, 1000), name=names["c1"]),
        "c2": wav(tmp_path, at(0, 1000), name=names["c2"]),
        "c3": wav(tmp_path, at(0, 1000), at(1, 2000), name=names["c3"]),
        "c4": wav(tmp_path, at(0, 1000), name=names["c4"]),
        "c5": wav(tmp_path, at(0, 1000), name=names["c5"]),
    }
    cues = [["c1", 1, 1000, "k1"], ["c2", 1, 1000, "k2"], ["c3", 1, 1000, "k3"], ["c3", 2, 2000, "k4"],
            ["c4", 1, 1000, "k5"], ["c5", 1, 1000, "k6"]]
    state = {
        "contents": [{"id": c, "title": c.upper(), "artist": "X", "path": str(p)} for c, p in paths.items()],
        "playlists": [{"id": "p1", "name": "Set", "songs": [[f"s{i}", c] for i, c in enumerate(paths)]}],
        "cues": cues,
    }
    db = tmp_path / "Master" / "master.db"
    db.parent.mkdir()
    db.write_text(json.dumps(state))
    (db.parent / "master.db-wal").write_bytes(b"wal")
    (db.parent / "masterPlaylists6.xml").write_text("<playlists/>")
    backend = FakeBackend()
    monkeypatch.setattr(rd, "default_backend", lambda: backend)
    monkeypatch.setattr(rd, "find_database", lambda: db)
    monkeypatch.setattr(rd, "rekordbox_running", lambda: False)
    monkeypatch.setattr(serato_sync, "is_serato_running", lambda: False)
    return {"tmp": tmp_path, "db": db, "paths": paths, "backend": backend}


def remember_all():
    preview = server.remember_agreed_cues(use_apple_music_paths=False)
    return server.remember_agreed_cues(
        dry_run=False, expected_tracks=preview["tracksToRemember"], use_apple_music_paths=False
    )


def edit_rekordbox(lib, change):
    state = json.loads(lib["db"].read_text())
    change(state)
    lib["db"].write_text(json.dumps(state))


def db_cues(lib, content):
    return sorted((c[1], c[2]) for c in json.loads(lib["db"].read_text())["cues"] if c[0] == content)


class TestRemembering:
    def test_agreeing_tracks_are_remembered_after_a_preview_and_it_can_be_undone(self, lib):
        before = {n: p.read_bytes() for n, p in lib["paths"].items()}
        preview = server.remember_agreed_cues(use_apple_music_paths=False)

        assert (preview["tracksToRemember"], preview["withSharedCues"]) == (5, 5) and not record_path().exists()

        done = server.remember_agreed_cues(dry_run=False, expected_tracks=5, use_apple_music_paths=False)

        assert len(load_records()) == 5 and "undo_keep_serato_only_cues" in done["summary"]
        assert {n: p.read_bytes() for n, p in lib["paths"].items()} == before
        assert server.remember_agreed_cues(use_apple_music_paths=False)["tracksToRemember"] == 0

        server.undo_keep_serato_only_cues(dry_run=False)
        assert load_records() == {}

    def test_a_track_with_no_serato_tag_and_no_cues_is_remembered_as_having_nothing_shared(self, lib):
        from serato_helpers import make_wav

        path = make_wav(lib["tmp"] / "plain.wav")
        state = json.loads(lib["db"].read_text())
        state["contents"].append({"id": "c9", "title": "C9", "artist": "X", "path": str(path)})
        state["playlists"][0]["songs"].append(["s9", "c9"])
        lib["db"].write_text(json.dumps(state))

        result = server.remember_agreed_cues(track_ids=["c9"], use_apple_music_paths=False)

        assert (result["tracksToRemember"], result["withNoCues"]) == (1, 1)
        server.remember_agreed_cues(track_ids=["c9"], dry_run=False, expected_tracks=1, use_apple_music_paths=False)
        assert load_records()["c9"].pairs == () and load_records()["c9"].serato_only == ()

    def test_it_needs_the_dry_runs_count(self, lib):
        with pytest.raises(ToolError, match="dry run"):
            server.remember_agreed_cues(dry_run=False, expected_tracks=4, use_apple_music_paths=False)

        assert not record_path().exists()

    def test_an_empty_selection_means_nothing(self, lib):
        assert server.remember_agreed_cues(track_ids=[], use_apple_music_paths=False)["tracksToRemember"] == 0


class TestTwoWaySync:
    @pytest.fixture
    def edited(self, lib):
        remember_all()
        tmp = lib["tmp"]
        edit_rekordbox(lib, lambda s: s["cues"].append(["c1", 2, 3000, "new1"]))  # added in Rekordbox
        rewrite_serato(tmp, "two.wav", at(0, 1000), at(2, 4000))  # added in Serato
        edit_rekordbox(lib, lambda s: s.update(cues=[c for c in s["cues"] if c[3] != "k3"]))  # deleted in Rekordbox
        rewrite_serato(tmp, "four.wav", at(0, 1500))  # moved in Serato
        return lib

    def test_the_report_sees_four_changes_and_nothing_to_choose(self, edited):
        report = server.report_two_way_sync(show="changes", use_apple_music_paths=False)

        assert (report["changes"], report["needsChoice"]) == (4, 0)

    def test_the_dry_run_counts_both_programs_and_the_deletions_and_writes_nothing(self, edited):
        before = {n: p.read_bytes() for n, p in edited["paths"].items()}
        db_before = edited["db"].read_bytes()

        result = server.sync_cues_both_ways(use_apple_music_paths=False)

        assert (result["tracksToSync"], result["cueChanges"]) == (4, 4)
        assert result["rekordbox"] == {"add": 1, "move": 1} and result["serato"] == {"add": 1, "remove": 1}
        assert (result["cuesDeletedInRekordbox"], result["cuesDeletedInSerato"]) == (0, 1)
        assert "deletes 0 cue(s) in Rekordbox and 1 in Serato" in result["summary"]
        assert {n: p.read_bytes() for n, p in edited["paths"].items()} == before
        assert edited["db"].read_bytes() == db_before

    def test_it_writes_both_programs_remembers_them_and_one_undo_reverses_all(self, edited):
        before = {n: p.read_bytes() for n, p in edited["paths"].items()}
        records_before = load_records()

        done = server.sync_cues_both_ways(
            dry_run=False, expected_tracks=4, expected_cue_changes=4, use_apple_music_paths=False
        )

        assert done["tracksRemembered"] == 4 and done["notRemembered"] == [] and done["filesThatFailedAndWereRestored"] == []
        assert read_cue_slots(edited["paths"]["c1"]) == {0: 1000, 1: 3000}  # Rekordbox's new cue reached Serato
        assert db_cues(edited, "c2") == [(1, 1000), (3, 4000)]  # Serato's new cue reached Rekordbox
        assert read_cue_slots(edited["paths"]["c3"]) == {1: 2000}  # the deletion reached Serato
        assert db_cues(edited, "c4") == [(1, 1500)]  # the move reached Rekordbox
        assert db_cues(edited, "c5") == [(1, 1000)] and read_cue_slots(edited["paths"]["c5"]) == {0: 1000}
        after = server.report_two_way_sync(show="all", use_apple_music_paths=False)
        assert (after["agree"], after["changes"], after["needsChoice"]) == (5, 0, 0)
        assert server.sync_cues_both_ways(use_apple_music_paths=False)["tracksToSync"] == 0  # stable: nothing more

        preview = server.undo_two_way_changes(done["journal"])
        assert (preview["tracksRecordRestored"], preview["filesRestored"], preview["rekordboxTracksRestored"]) == (4, 2, 2)
        assert (preview["alsoPutBackInRekordbox"], preview["alsoPutBackInSerato"]) == (2, 2)
        assert db_cues(edited, "c1") == [(1, 1000), (2, 3000)] and read_cue_slots(edited["paths"]["c1"]) == {0: 1000, 1: 3000}

        undone = server.undo_two_way_changes(done["journal"], dry_run=False)

        # Both programs are back to what they agreed on before: the edits that were carried across are gone from both.
        assert (undone["alsoPutBackInRekordbox"], undone["alsoPutBackInSerato"], undone["otherProgramLeftAlone"]) == (2, 2, [])
        for content in ("c1", "c2", "c3", "c4", "c5"):
            assert db_cues(edited, content) == ([(1, 1000), (2, 2000)] if content == "c3" else [(1, 1000)])
            assert read_cue_slots(edited["paths"][content]) == ({0: 1000, 1: 2000} if content == "c3" else {0: 1000})

        assert load_records() == records_before
        assert before["c5"] == edited["paths"]["c5"].read_bytes()
        assert server.report_two_way_sync(show="all", use_apple_music_paths=False)["changes"] == 0
        assert server.sync_cues_both_ways(use_apple_music_paths=False)["tracksToSync"] == 0

        # The put-back is itself journalled, and can be undone by the same tool.
        again = server.undo_two_way_changes(done["journal"], dry_run=False)
        assert again["tracksRecordRestored"] == 0 and again["alsoPutBackInRekordbox"] == 0

        server.undo_two_way_changes(undone["otherProgramJournal"], dry_run=False)
        assert db_cues(edited, "c1") == [(1, 1000), (2, 3000)] and read_cue_slots(edited["paths"]["c2"]) == {0: 1000, 2: 4000}

    def test_it_needs_the_dry_runs_numbers_and_writes_nothing_otherwise(self, edited):
        db_before = edited["db"].read_bytes()

        for counts in [(None, None), (3, 4), (4, 5)]:
            with pytest.raises(ToolError, match="dry run"):
                server.sync_cues_both_ways(
                    dry_run=False, expected_tracks=counts[0], expected_cue_changes=counts[1], use_apple_music_paths=False
                )

        assert edited["db"].read_bytes() == db_before

    @pytest.mark.parametrize("which", ["rekordbox", "serato"])
    def test_it_refuses_while_either_program_is_running(self, edited, monkeypatch, which):
        target, name = (rd, "rekordbox_running") if which == "rekordbox" else (serato_sync, "is_serato_running")
        monkeypatch.setattr(target, name, lambda: True)
        db_before = edited["db"].read_bytes()

        with pytest.raises(ToolError, match="must both be closed"):
            server.sync_cues_both_ways(
                dry_run=False, expected_tracks=4, expected_cue_changes=4, use_apple_music_paths=False
            )

        assert edited["db"].read_bytes() == db_before

    def test_an_empty_selection_syncs_nothing_and_a_selection_only_narrows(self, edited):
        assert server.sync_cues_both_ways(track_ids=[], use_apple_music_paths=False)["tracksToSync"] == 0
        assert server.sync_cues_both_ways(track_ids=["c1", "c5"], use_apple_music_paths=False)["tracksToSync"] == 1

    def test_a_track_where_both_sides_changed_is_not_touched(self, edited):
        rewrite_serato(edited["tmp"], "one.wav", at(0, 1000), at(1, 3500))  # c1 now differs on both sides

        result = server.sync_cues_both_ways(use_apple_music_paths=False)

        assert result["tracksToSync"] == 3 and result["needChoice"] == 1

    def test_a_track_that_rekordbox_would_refuse_is_left_out_whole_and_the_rest_still_sync(self, edited, monkeypatch):
        from cuebridge.services.rekordbox import cue_edits

        real = cue_edits.plan_edits

        def refuse_c2(snapshot, wanted):
            plan = real(snapshot, [w for w in wanted if w.content_id != "c2"])
            plan.refused += [(w.title or w.content_id, "a test refusal") for w in wanted if w.content_id == "c2"]
            return plan

        monkeypatch.setattr(cue_edits, "plan_edits", refuse_c2)
        before = edited["db"].read_text()

        result = server.sync_cues_both_ways(use_apple_music_paths=False)

        assert [row["trackId"] for row in result["leftOut"]] == ["c2"] and "a test refusal" in result["leftOut"][0]["why"]
        assert result["tracksToSync"] == 3

        done = server.sync_cues_both_ways(
            dry_run=False, expected_tracks=3, expected_cue_changes=3, use_apple_music_paths=False
        )

        assert db_cues(edited, "c2") == [(1, 1000)]  # left out: Rekordbox kept its cues
        assert [p.slot for p in load_records()["c2"].pairs] == [0]  # and its record is unchanged
        assert done["tracksRemembered"] == 3
        assert read_cue_slots(edited["paths"]["c1"]) == {0: 1000, 1: 3000}
        assert edited["db"].read_text() != before


class TestUndoOfACarriedEdit:
    def test_a_cue_changed_since_the_run_is_left_alone_and_said_so(self, lib):
        remember_all()
        rewrite_serato(lib["tmp"], "four.wav", at(0, 1500))  # moved in Serato: carried into Rekordbox
        done = server.sync_cues_both_ways(
            dry_run=False, expected_tracks=1, expected_cue_changes=1, use_apple_music_paths=False
        )
        rewrite_serato(lib["tmp"], "four.wav", at(0, 9000))  # moved again in Serato afterwards

        undone = server.undo_two_way_changes(done["journal"], dry_run=False)

        assert undone["alsoPutBackInSerato"] == 0 and "changed since" in undone["otherProgramLeftAlone"][0]["why"]
        assert read_cue_slots(lib["paths"]["c4"]) == {0: 9000}  # the later edit was not overwritten

    def test_a_settle_run_does_not_put_the_other_program_back(self, lib):
        edit_rekordbox(lib, lambda s: s["cues"].append(["c1", 2, 3000, "new"]))  # Rekordbox has a cue Serato lacks
        done = server.settle_two_way_choices_with_rekordbox(
            ["c1"], dry_run=False, expected_files=1, use_apple_music_paths=False
        )
        assert read_cue_slots(lib["paths"]["c1"]) == {0: 1000, 1: 3000}

        undone = server.undo_two_way_changes(done["journal"], dry_run=False)

        assert undone["alsoPutBackInRekordbox"] == 0 and db_cues(lib, "c1") == [(1, 1000), (2, 3000)]
        assert read_cue_slots(lib["paths"]["c1"]) == {0: 1000}  # only the file was put back


class TestTheLinkedJournal:
    def test_a_missing_journal_says_so(self, lib):
        with pytest.raises(ToolError, match="no two-way journal"):
            server.undo_two_way_changes()
