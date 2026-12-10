import json

import pytest
from serato_helpers import (
    AUDIO_WITH_LAME,
    BPMLOCK,
    COLOR,
    EMPTY_LEGACY,
    REAL_LEGACY,
    REAL_LEGACY_CUES,
    make_mp3,
    make_wav,
    rb_cue,
    rb_track,
)

from cuebridge.services.compare import two_way_report as tw
from cuebridge.services.cues.sync_record import HOT, CuePair, TrackRecord, record_path, save_records
from cuebridge.services.serato.markers import CueEntry, RawEntry
from cuebridge.services.serato.tags import NoCueTag, UnsupportedFileError, read_cue_slots


def wav(tmp_path, *cues, name="a.wav", legacy=None):
    return make_wav(tmp_path / name, [COLOR, *cues, BPMLOCK], legacy=legacy)


def at(slot, ms):
    return CueEntry(slot, ms, "#cc0000")


def standing(track, record=None):
    (item,) = tw.build_report([track], {track.trackId: record} if record else {}).items
    return item


class TestReadCueSlots:
    def test_it_gives_slot_and_time(self, tmp_path):
        assert read_cue_slots(wav(tmp_path, at(0, 1000), at(6, 2000))) == {0: 1000, 6: 2000}

    def test_agreeing_older_tag_is_accepted(self, tmp_path):
        path = make_mp3(tmp_path / "a.mp3", [COLOR, *REAL_LEGACY_CUES, BPMLOCK], legacy=REAL_LEGACY)

        assert read_cue_slots(path) == {c.index: c.position_ms for c in REAL_LEGACY_CUES}

    @pytest.mark.parametrize("entries,legacy,why", [
        ([COLOR, at(0, 1000)], EMPTY_LEGACY, "disagree"),
        ([COLOR], REAL_LEGACY, "disagree"),
        ([COLOR, RawEntry("CUE", b"\x00\x01")], None, "can't be read"),
        ([COLOR, at(0, 1000), at(0, 2000)], None, "can't be read"),
        ([COLOR, at(0, 1000)], b"junk", "couldn't be read"),
        (None, REAL_LEGACY, "older cue tag"),
    ])
    def test_any_doubt_is_an_error_not_fewer_cues(self, tmp_path, entries, legacy, why):
        path = make_mp3(tmp_path / "a.mp3", entries, legacy=legacy, audio=AUDIO_WITH_LAME)

        with pytest.raises(UnsupportedFileError, match=why):
            read_cue_slots(path)

    def test_no_tag_is_told_apart_from_no_cues(self, tmp_path):
        assert read_cue_slots(wav(tmp_path)) == {}

        with pytest.raises(NoCueTag):
            read_cue_slots(make_wav(tmp_path / "plain.wav"))


class TestStanding:
    def test_the_same_cues_agree(self, tmp_path):
        assert standing(rb_track(wav(tmp_path, at(0, 1000)), rb_cue(slot=0, ms=1000))).status == tw.AGREE

    def test_no_cues_in_either(self, tmp_path):
        assert standing(rb_track(wav(tmp_path))).status == tw.NO_CUES
        assert standing(rb_track(make_wav(tmp_path / "plain.wav"))).status == tw.NO_CUES

    def test_rekordbox_cues_and_no_serato_tag(self, tmp_path):
        track = rb_track(make_wav(tmp_path / "plain.wav"), rb_cue(slot=0, ms=1000))

        assert standing(track).status == tw.NO_SERATO_TAG

    def test_a_tag_that_has_gone_is_not_read_as_deleted_cues(self, tmp_path):
        track = rb_track(make_wav(tmp_path / "plain.wav"), rb_cue(slot=0, ms=1000))
        item = standing(track, TrackRecord((CuePair(HOT, 0, 1000, 1000),)))

        assert item.status == tw.UNREADABLE and "gone" in item.reason

    def test_with_a_record_a_one_sided_change_needs_no_choice(self, tmp_path):
        track = rb_track(wav(tmp_path, at(0, 1000)), rb_cue(slot=0, ms=1000), rb_cue(slot=1, ms=2000))

        assert standing(track, TrackRecord((CuePair(HOT, 0, 1000, 1000),))).status == tw.CHANGES

    @pytest.mark.parametrize("serato,rekordbox,pattern", [
        ([at(0, 1000)], [], tw.ONLY_SERATO),
        ([], [rb_cue(slot=0, ms=1000)], tw.ONLY_REKORDBOX),
        ([], [rb_cue("memory", None, 1000)], tw.ONLY_MEMORY),
        ([at(0, 1500)], [rb_cue(slot=0, ms=1000)], tw.SAME_SLOT),
        ([at(1, 5000)], [rb_cue(slot=0, ms=1000)], tw.BOTH),
        ([at(0, 5000)], [rb_cue("loop", 0, 1000)], tw.OTHER),
    ])
    def test_tracks_needing_a_choice_are_sorted_by_pattern(self, tmp_path, serato, rekordbox, pattern):
        item = standing(rb_track(wav(tmp_path, *serato), *rekordbox))

        assert (item.status, item.pattern) == (tw.NEEDS_CHOICE, pattern)

    def test_the_gap_is_measured_after_the_timing_correction(self, tmp_path):
        path = make_mp3(tmp_path / "a.mp3", [COLOR, at(0, 1495)], audio=AUDIO_WITH_LAME)

        assert standing(rb_track(path, rb_cue(slot=0, ms=1000))).slot_gaps == ((0, 500),)

    def test_a_track_with_unread_rekordbox_cues_is_never_planned(self, tmp_path):
        track = rb_track(wav(tmp_path, at(0, 1000)))
        (item,) = tw.build_report([track], {}, incomplete=frozenset({"1"})).items

        assert (item.status, item.plan) == (tw.UNREADABLE, None)

    def test_two_tracks_on_one_file_are_not_planned(self, tmp_path):
        path = wav(tmp_path, at(0, 1000))
        tracks = [rb_track(path, track_id="1"), rb_track(path, rb_cue(slot=0, ms=1000), track_id="2")]

        assert [i.status for i in tw.build_report(tracks, {}).items] == [tw.UNREADABLE] * 2


class TestTool:
    @pytest.fixture
    def files(self, tmp_path, monkeypatch):
        from test_rekordbox_db import FakeBackend

        from cuebridge import mcp_server as server
        from cuebridge.services.rekordbox import db as rd

        monkeypatch.setenv("CUEBRIDGE_HOME", str(tmp_path / "home"))
        server.reset_state()
        files = {
            "c1": wav(tmp_path, at(0, 1000), name="one.wav"),  # agrees
            "c2": wav(tmp_path, at(0, 1000), name="two.wav"),  # only in Serato
            "c3": wav(tmp_path, at(0, 1000), name="three.wav"),  # in no playlist, no Rekordbox cue
            "c4": wav(tmp_path, at(0, 1000), name="four.wav"),  # has a Rekordbox cue of a kind that isn't understood
        }
        state = {
            "contents": [{"id": c, "title": c.upper(), "artist": "X", "path": str(p)} for c, p in files.items()],
            "playlists": [{"id": "p1", "name": "Set", "songs": [["s1", "c1"], ["s2", "c2"], ["s3", "c4"]]}],
            "cues": [["c1", 1, 1000, "k1"], ["c4", 4, 1000, "k2"]],
        }
        db = tmp_path / "master.db"
        db.write_text(json.dumps(state))
        backend = FakeBackend()
        monkeypatch.setattr(rd, "default_backend", lambda: backend)
        monkeypatch.setattr(rd, "find_database", lambda: db)
        return {**files, "db": db}

    def test_it_reports_and_writes_nothing(self, files):
        from cuebridge import mcp_server as server

        before = {name: path.read_bytes() for name, path in files.items()}
        result = server.report_two_way_sync(use_apple_music_paths=False)

        assert (result["tracksLookedAt"], result["agree"], result["needsChoice"], result["unreadable"]) == (3, 1, 1, 1)
        assert result["patterns"] == {tw.ONLY_SERATO: 1}
        assert result["tracks"][0]["choices"][0]["slot"] == 1
        assert "no tool can copy cues" in result["summary"]
        assert {name: path.read_bytes() for name, path in files.items()} == before
        assert not record_path().exists()

    def test_it_pages_and_says_so(self, files):
        from cuebridge import mcp_server as server

        result = server.report_two_way_sync(show="all", limit=1, use_apple_music_paths=False)

        assert (result["total"], result["returned"], result["hasMore"]) == (3, 1, True)
        assert "lists only 1 of the 3" in result["summary"]

    def test_it_uses_a_saved_record(self, files):
        from cuebridge import mcp_server as server

        save_records({"c2": TrackRecord((CuePair(HOT, 0, 1000, 1000),))})
        result = server.report_two_way_sync(show="needs_choice", use_apple_music_paths=False)

        # Every recorded cue is gone from Rekordbox, which is asked about and not carried across.
        assert result["tracksWithASyncRecord"] == 1
        assert result["tracks"][0]["choices"][0]["reason"] == "all_cues_gone"

    def test_a_bad_show_value_is_refused(self, files):
        from mcp.server.mcpserver.exceptions import ToolError

        from cuebridge import mcp_server as server

        with pytest.raises(ToolError, match="show must be one of"):
            server.report_two_way_sync(show="everything")

    def test_keeping_previews_first_then_saves_and_can_be_undone(self, files):
        from cuebridge import mcp_server as server

        before = {name: path.read_bytes() for name, path in files.items()}
        preview = server.keep_serato_only_cues(use_apple_music_paths=False)

        assert (preview["tracksToRemember"], preview["cuesToKeepInSeratoOnly"]) == (1, 1)
        assert preview["tracks"][0]["title"] == "C2" and "leaves these cues in place" in preview["summary"]
        assert not record_path().exists()

        done = server.keep_serato_only_cues(
            dry_run=False, expected_tracks=1, expected_cues=1, use_apple_music_paths=False
        )
        after = server.report_two_way_sync(use_apple_music_paths=False)

        assert "undo_keep_serato_only_cues" in done["summary"]
        assert (after["needsChoice"], after["seratoOnlyKept"], after["canKeepInSerato"]) == (0, 1, 0)
        assert server.keep_serato_only_cues(use_apple_music_paths=False)["tracksToRemember"] == 0
        assert {name: path.read_bytes() for name, path in files.items()} == before

        assert server.undo_keep_serato_only_cues()["tracksThatWouldBeRestored"] == 1
        server.undo_keep_serato_only_cues(dry_run=False)
        assert server.report_two_way_sync(use_apple_music_paths=False)["needsChoice"] == 1

    @pytest.mark.parametrize("expected", [(None, None), (2, 1), (1, 2)])
    def test_keeping_needs_the_counts_from_the_dry_run(self, files, expected):
        from mcp.server.mcpserver.exceptions import ToolError

        from cuebridge import mcp_server as server

        with pytest.raises(ToolError, match="dry run"):
            server.keep_serato_only_cues(
                dry_run=False, expected_tracks=expected[0], expected_cues=expected[1], use_apple_music_paths=False
            )

        assert not record_path().exists()

    @pytest.mark.parametrize("ids,count,refused", [([], 0, []), (["c1", "c2"], 1, ["c1"])])
    def test_a_selection_is_never_widened(self, files, ids, count, refused):
        from cuebridge import mcp_server as server

        result = server.keep_serato_only_cues(track_ids=ids, use_apple_music_paths=False)

        assert (result["tracksToRemember"], result["notEligible"]) == (count, refused)


    def test_settling_with_rekordbox_previews_then_writes_and_remembers(self, files, monkeypatch):
        from cuebridge import mcp_server as server
        from cuebridge.services.serato import sync as serato_sync

        monkeypatch.setattr(serato_sync, "is_serato_running", lambda: False)
        state = json.loads(files["db"].read_text())
        state["cues"].append(["c2", 1, 2000, "k3"])  # Rekordbox and Serato now differ in slot 1 of C2
        files["db"].write_text(json.dumps(state))
        before = files["c2"].read_bytes()

        assert server.report_two_way_sync(use_apple_music_paths=False)["needsChoice"] == 1
        preview = server.settle_two_way_choices_with_rekordbox(["c2", "c1"], use_apple_music_paths=False)

        assert (preview["filesToChange"], preview["existingSeratoCuesMoved"], preview["notEligible"]) == (1, 1, ["c1"])
        assert files["c2"].read_bytes() == before and not record_path().exists()

        done = server.settle_two_way_choices_with_rekordbox(
            ["c2", "c1"], dry_run=False, expected_files=1, use_apple_music_paths=False
        )

        assert (done["filesWritten"], done["tracksRemembered"], done["notRemembered"]) == (1, 1, [])
        assert read_cue_slots(files["c2"]) == {0: 2000}
        assert "undo_two_way_changes" in done["summary"] and done["journal"]
        after = server.report_two_way_sync(use_apple_music_paths=False)
        assert (after["needsChoice"], after["agree"], after["tracksWithASyncRecord"]) == (0, 2, 1)

    def test_one_undo_puts_back_the_file_and_the_record(self, files, monkeypatch):
        from cuebridge import mcp_server as server
        from cuebridge.services.serato import sync as serato_sync

        monkeypatch.setattr(serato_sync, "is_serato_running", lambda: False)
        state = json.loads(files["db"].read_text())
        state["cues"].append(["c2", 1, 2000, "k3"])
        files["db"].write_text(json.dumps(state))
        before = files["c2"].read_bytes()
        done = server.settle_two_way_choices_with_rekordbox(
            ["c2"], dry_run=False, expected_files=1, use_apple_music_paths=False
        )
        assert files["c2"].read_bytes() != before and record_path().exists()

        preview = server.undo_two_way_changes(done["journal"])

        assert (preview["tracksRecordRestored"], preview["filesRestored"]) == (1, 1)
        assert files["c2"].read_bytes() != before  # a preview changes nothing

        undone = server.undo_two_way_changes(done["journal"], dry_run=False)

        assert (undone["tracksRecordRestored"], undone["filesRestored"]) == (1, 1)
        assert files["c2"].read_bytes() == before
        assert server.report_two_way_sync(use_apple_music_paths=False)["tracksWithASyncRecord"] == 0

    def test_the_undo_refuses_while_serato_is_running_and_changes_nothing(self, files, monkeypatch):
        from mcp.server.mcpserver.exceptions import ToolError

        from cuebridge import mcp_server as server
        from cuebridge.services.serato import sync as serato_sync

        monkeypatch.setattr(serato_sync, "is_serato_running", lambda: False)
        state = json.loads(files["db"].read_text())
        state["cues"].append(["c2", 1, 2000, "k3"])
        files["db"].write_text(json.dumps(state))
        done = server.settle_two_way_choices_with_rekordbox(
            ["c2"], dry_run=False, expected_files=1, use_apple_music_paths=False
        )
        monkeypatch.setattr(serato_sync, "is_serato_running", lambda: True)

        with pytest.raises(ToolError, match="Serato DJ Pro is running"):
            server.undo_two_way_changes(done["journal"], dry_run=False)

        assert record_path().exists()
        assert server.report_two_way_sync(use_apple_music_paths=False)["tracksWithASyncRecord"] == 1

    def test_undoing_with_no_journal_says_so(self, files):
        from mcp.server.mcpserver.exceptions import ToolError

        from cuebridge import mcp_server as server

        with pytest.raises(ToolError, match="no two-way journal"):
            server.undo_two_way_changes()

    def test_settling_needs_the_dry_runs_count(self, files, monkeypatch):
        from mcp.server.mcpserver.exceptions import ToolError

        from cuebridge import mcp_server as server
        from cuebridge.services.serato import sync as serato_sync

        monkeypatch.setattr(serato_sync, "is_serato_running", lambda: False)
        state = json.loads(files["db"].read_text())
        state["cues"].append(["c2", 1, 2000, "k3"])
        files["db"].write_text(json.dumps(state))
        before = files["c2"].read_bytes()

        with pytest.raises(ToolError, match="dry run"):
            server.settle_two_way_choices_with_rekordbox(
                ["c2"], dry_run=False, expected_files=5, use_apple_music_paths=False
            )

        assert files["c2"].read_bytes() == before and not record_path().exists()

    def test_settling_an_empty_selection_does_nothing_and_a_track_without_rekordbox_cues_is_skipped(self, files):
        from cuebridge import mcp_server as server

        before = files["c2"].read_bytes()
        empty = server.settle_two_way_choices_with_rekordbox([], use_apple_music_paths=False)
        only_serato = server.settle_two_way_choices_with_rekordbox(["c2"], use_apple_music_paths=False)

        assert empty["filesToChange"] == 0 and empty["filesSkipped"] == []
        assert only_serato["filesToChange"] == 0 and "no cues" in only_serato["filesSkipped"][0]["why"]
        assert files["c2"].read_bytes() == before
