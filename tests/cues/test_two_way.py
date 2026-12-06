import random

import pytest

from cuebridge.models import Cue
from cuebridge.services.cues import two_way
from cuebridge.services.cues.cue_timing import TimingOffset
from cuebridge.services.cues.sync_record import (
    HOT,
    MEMORY,
    CuePair,
    SeratoCue,
    SyncRecordError,
    TrackRecord,
    apply_changes,
    latest_journal,
    load_records,
    record_path,
    save_records,
    undo_changes,
)

EXACT = TimingOffset(0.0, "measured", "")
MP3 = TimingOffset(5.5, "measured", "")
ESTIMATED = TimingOffset(-26.0, "estimated", "")
UNKNOWN = TimingOffset(0.0, "unverified", "")


def cue(kind, ms, slot=None):
    return Cue(id=f"{kind}-{slot}-{ms}", source="rekordbox", cueType=kind, cueIndex=slot, timeMs=ms)


def hot(slot, ms):
    return cue("hotcue", ms, slot)


def memory(ms):
    return cue("memory", ms)


def loop(slot, ms=9000):
    return cue("loop", ms, slot)


def record(*pairs):
    return TrackRecord(tuple(CuePair(*p) for p in pairs))


def plan(previous, rekordbox, serato, offset=EXACT):
    return two_way.plan_track(previous, rekordbox, serato, offset)


def summary(result):
    return [(c.side, c.kind, c.origin, c.slot, c.ms) for c in result.changes]


def reasons(result):
    return [c.reason for c in result.choices]


ONE_HOT = record((HOT, 0, 1000, 1000))


class TestOneSideChanged:
    def test_nothing_changed(self):
        result = plan(ONE_HOT, [hot(0, 1000)], {0: 1000})

        assert (result.status, result.changes, result.record) == (two_way.IN_SYNC, (), ONE_HOT)

    @pytest.mark.parametrize("rekordbox,serato,expected", [
        ([hot(0, 1000), hot(1, 2000)], {0: 1000}, ("serato", "add", HOT, 1, 2000)),
        ([hot(0, 1000)], {0: 1000, 1: 2000}, ("rekordbox", "add", HOT, 1, 2000)),
        ([hot(0, 1500)], {0: 1000}, ("serato", "move", HOT, 0, 1500)),
        ([hot(0, 1000)], {0: 1500}, ("rekordbox", "move", HOT, 0, 1500)),
    ])
    def test_it_is_carried_to_the_other(self, rekordbox, serato, expected):
        result = plan(ONE_HOT, rekordbox, serato)

        assert result.status == two_way.CHANGES
        assert summary(result) == [expected]

    @pytest.mark.parametrize("deleted_in,expected", [
        ("rekordbox", ("serato", "remove", HOT, 1, None)),
        ("serato", ("rekordbox", "remove", HOT, 1, None)),
    ])
    def test_a_deletion_is_carried_and_not_mistaken_for_an_addition(self, deleted_in, expected):
        previous = record((HOT, 0, 1000, 1000), (HOT, 1, 2000, 2000))
        rekordbox, serato = [hot(0, 1000), hot(1, 2000)], {0: 1000, 1: 2000}

        if deleted_in == "rekordbox":
            rekordbox = rekordbox[:1]
        else:
            del serato[1]

        assert summary(plan(previous, rekordbox, serato)) == [expected]

    def test_timing_is_corrected_only_on_a_cue_being_carried(self):
        previous = record((HOT, 0, 1000, 995))
        result = plan(previous, [hot(0, 1000)], {0: 995, 1: 2000}, MP3)

        assert summary(result) == [("rekordbox", "add", HOT, 1, 2006)]
        assert result.record.pairs == (CuePair(HOT, 0, 1000, 995), CuePair(HOT, 1, 2006, 2000))

    def test_a_changed_timing_estimate_moves_nothing_already_agreed(self):
        assert plan(record((HOT, 0, 1000, 1026)), [hot(0, 1000)], {0: 1026}, EXACT).status == two_way.IN_SYNC

    @pytest.mark.parametrize("rekordbox,serato", [([hot(0, 1500)], {0: 1026}), ([hot(0, 1000)], {0: 1600})])
    def test_a_time_converted_by_estimate_must_be_checked_by_hand(self, rekordbox, serato):
        result = plan(record((HOT, 0, 1000, 1026)), rekordbox, serato, ESTIMATED)

        assert [c.check_by_hand for c in result.changes] == [True]

    def test_an_unknown_correction_never_writes_a_time_into_rekordbox(self):
        result = plan(ONE_HOT, [hot(0, 1000)], {0: 1000, 1: 2000}, UNKNOWN)

        assert (result.status, result.record, reasons(result)) == (two_way.NEEDS_CHOICE, None, [two_way.TIMING_UNKNOWN])
        assert result.changes == ()


class TestBothSidesChanged:
    @pytest.mark.parametrize("rekordbox,serato", [
        ([hot(0, 1500)], {0: 1700}),
        ([hot(0, 1500)], {1: 5000}),  # moved on one side, deleted on the other
        ([hot(0, 1000), hot(2, 3000)], {0: 1000, 2: 4000}),  # both added to one slot
    ])
    def test_differently_is_the_users_choice(self, rekordbox, serato):
        result = plan(ONE_HOT, rekordbox, serato)

        assert (result.status, result.record) == (two_way.NEEDS_CHOICE, None)
        assert two_way.BOTH_CHANGED in reasons(result)

    @pytest.mark.parametrize("rekordbox,serato", [
        ([hot(0, 1500)], {0: 1500}),
        ([hot(0, 1000), hot(2, 3000)], {0: 1000, 2: 3000}),
    ])
    def test_the_same_way_needs_no_write(self, rekordbox, serato):
        assert plan(ONE_HOT, rekordbox, serato).status == two_way.IN_SYNC


class TestDoubt:
    def test_unreadable_serato_is_not_a_deletion(self):
        result = plan(ONE_HOT, [hot(0, 1000)], None)

        assert (result.status, result.changes, result.record) == (two_way.UNREADABLE, (), None)

    @pytest.mark.parametrize("rekordbox,serato,side", [([], {0: 1000}, "rekordbox"), ([hot(0, 1000)], {}, "serato")])
    def test_every_cue_gone_from_one_side_is_not_carried(self, rekordbox, serato, side):
        result = plan(ONE_HOT, rekordbox, serato)

        assert result.changes == ()
        assert [(c.reason, c.side) for c in result.choices] == [(two_way.ALL_CUES_GONE, side)]

    def test_every_cue_gone_from_both_is_agreement(self):
        result = plan(ONE_HOT, [], {})

        assert (result.status, result.record) == (two_way.IN_SYNC, TrackRecord())

    @pytest.mark.parametrize("rekordbox,serato", [
        ([hot(8, 1000)], {}),
        ([hot(0, 1000)], {9: 1000}),
        ([hot(0, 1000), hot(0, 2000)], {0: 1000}),
    ])
    def test_slots_that_cannot_be_represented_hold_the_track(self, rekordbox, serato):
        assert reasons(plan(ONE_HOT, rekordbox, serato)) == [two_way.UNSUPPORTED_SLOT]


class TestFirstSync:
    def test_agreement_is_remembered(self):
        result = plan(None, [hot(0, 1000), memory(2000)], {0: 995, 5: 1995}, MP3)

        assert result.status == two_way.IN_SYNC
        assert result.record == record((HOT, 0, 1000, 995), (MEMORY, 5, 2000, 1995))

    @pytest.mark.parametrize("rekordbox,serato", [
        ([hot(0, 1000)], {}),
        ([], {0: 1000}),
        ([memory(1000)], {}),
        ([hot(0, 1000)], {0: 1500}),
        ([hot(0, 1000), memory(1000)], {0: 1000, 1: 1000}),  # a second Serato cue is not silently removed
    ])
    def test_any_difference_is_the_users_choice(self, rekordbox, serato):
        result = plan(None, rekordbox, serato)

        assert (result.status, result.record) == (two_way.NEEDS_CHOICE, None)
        assert set(reasons(result)) == {two_way.FIRST_SYNC_DIFFERENCE}
        assert result.changes == ()

    def test_no_cues_anywhere_is_agreement(self):
        assert plan(None, [], {}).record == TrackRecord()


class TestMemoryCues:
    def test_new_ones_take_free_slots_after_hot_cues_and_loops(self):
        previous = record((HOT, 0, 1000, 1000))
        result = plan(previous, [hot(0, 1000), loop(1), memory(5000), memory(3000)], {0: 1000})

        assert summary(result) == [("serato", "add", MEMORY, 2, 3000), ("serato", "add", MEMORY, 3, 5000)]

    def test_one_keeps_its_slot_when_an_earlier_one_is_added(self):
        previous = record((MEMORY, 0, 5000, 5000))
        result = plan(previous, [memory(5000), memory(1000)], {0: 5000})

        assert summary(result) == [("serato", "add", MEMORY, 1, 1000)]

    @pytest.mark.parametrize("new_in", ["rekordbox", "serato"])
    def test_a_new_hot_cue_takes_the_slot_and_the_memory_cue_moves(self, new_in):
        previous = record((MEMORY, 1, 5000, 5000))
        rekordbox, serato = [memory(5000)], {1: 5000}

        if new_in == "rekordbox":
            rekordbox.append(hot(1, 2000))
            result = plan(previous, rekordbox, serato)
            assert ("serato", "add", HOT, 1, 2000) in summary(result)
            moved = [c for c in result.changes if c.kind == two_way.RELOCATE]
            assert [(c.old_slot, c.slot, c.ms) for c in moved] == [(1, 0, 5000)]
        else:
            # In Serato the user can only put a cue there by changing the memory cue's copy: not decided yet.
            serato[1] = 2000
            assert reasons(plan(previous, rekordbox, serato)) == [two_way.MEMORY_CHANGED_IN_SERATO]

    @pytest.mark.parametrize("serato", [{}, {0: 6000}, {3: 5000}])
    def test_moving_or_deleting_its_copy_in_serato_is_the_users_choice(self, serato):
        previous = record((HOT, 7, 100, 100), (MEMORY, 0, 5000, 5000))
        result = plan(previous, [hot(7, 100), memory(5000)], {7: 100, **serato})

        assert two_way.MEMORY_CHANGED_IN_SERATO in reasons(result)
        assert not any(c.side == "rekordbox" and c.ms == 5000 for c in result.changes)

    def test_its_copy_is_never_added_to_rekordbox_as_a_hot_cue(self):
        previous = record((MEMORY, 0, 5000, 5000))

        assert plan(previous, [memory(5000)], {0: 5000}).status == two_way.IN_SYNC

    def test_deleted_in_rekordbox_removes_the_copy(self):
        previous = record((HOT, 7, 100, 100), (MEMORY, 0, 5000, 5000))

        assert summary(plan(previous, [hot(7, 100)], {7: 100, 0: 5000})) == [("serato", "remove", MEMORY, 0, None)]

    def test_the_ones_without_room_are_reported(self):
        full = [hot(s, 1000 + s) for s in range(8)]
        result = plan(None, [*full, memory(9000)], {s: 1000 + s for s in range(8)})

        assert (result.status, result.memory_without_slot) == (two_way.IN_SYNC, (9000,))


def kept(*cues, pairs=()):
    return TrackRecord(tuple(CuePair(*p) for p in pairs), tuple(SeratoCue(*c) for c in cues))


class TestKeptInSerato:
    def keep(self, previous, rekordbox, serato, offset=UNKNOWN):
        return two_way.keep_in_serato(previous, rekordbox, serato, offset)

    def test_keeping_settles_a_first_sync_and_stays_settled(self):
        saved = self.keep(None, [], {0: 68, 1: 45000})

        assert saved == kept((0, 68), (1, 45000))
        result = plan(saved, [], {0: 68, 1: 45000}, UNKNOWN)
        assert (result.status, result.changes, result.record) == (two_way.IN_SYNC, (), saved)

    def test_agreeing_cues_are_remembered_beside_the_kept_one(self):
        saved = self.keep(None, [hot(0, 1000)], {0: 1000, 3: 68}, EXACT)

        assert saved == kept((3, 68), pairs=[(HOT, 0, 1000, 1000)])
        # The kept cue doesn't count as "Serato still has cues" if every shared one disappears.
        assert reasons(plan(saved, [hot(0, 1000)], {3: 68})) == [two_way.ALL_CUES_GONE]

    @pytest.mark.parametrize("rekordbox,serato", [
        ([], {0: 90}),  # moved in Serato
        ([], {}),  # deleted in Serato
        ([hot(0, 5000)], {0: 68}),  # Rekordbox put another cue in the slot
        ([loop(0)], {0: 68}),
    ])
    def test_a_change_to_a_kept_cue_or_its_slot_is_asked_about(self, rekordbox, serato):
        result = plan(kept((0, 68)), rekordbox, serato, UNKNOWN)

        assert (result.status, result.record) == (two_way.NEEDS_CHOICE, None)
        assert two_way.KEPT_CUE_CHANGED in reasons(result)
        assert result.changes == ()

    def test_rekordbox_gaining_the_same_cue_makes_it_a_shared_one(self):
        result = plan(kept((0, 68)), [hot(0, 68)], {0: 68})

        assert result.record == record((HOT, 0, 68, 68))

    def test_no_memory_cue_takes_its_slot(self):
        result = plan(kept((0, 68)), [memory(5000)], {0: 68})

        assert summary(result) == [("serato", "add", MEMORY, 1, 5000)]
        assert result.record.serato_only == (SeratoCue(0, 68),)

    @pytest.mark.parametrize("serato,expected", [({0: 90}, kept((0, 90))), ({}, TrackRecord())])
    def test_a_changed_kept_cue_can_be_kept_again_or_forgotten(self, serato, expected):
        assert self.keep(kept((0, 68)), [], serato) == expected

    def test_a_new_serato_cue_without_a_known_timing_can_be_kept(self):
        saved = self.keep(record((HOT, 0, 1000, 1000)), [hot(0, 1000)], {0: 1000, 1: 68})

        assert saved == kept((1, 68), pairs=[(HOT, 0, 1000, 1000)])

    @pytest.mark.parametrize("previous,rekordbox,serato,offset", [
        (None, [hot(0, 1000)], {0: 1000}, EXACT),  # nothing to keep
        (None, [hot(1, 1000)], {0: 68}, EXACT),  # Rekordbox has a cue Serato lacks too
        (None, [hot(0, 5000)], {0: 68}, EXACT),  # both use the slot
        (None, [loop(0)], {0: 68}, EXACT),
        (ONE_HOT, [hot(0, 1000)], {0: 2000}, UNKNOWN),  # a shared cue moved: not a new cue
        (record((HOT, 0, 1000, 1000)), [hot(0, 1000), hot(2, 3000)], {0: 1000, 1: 68}, UNKNOWN),  # a write is pending
        (None, [], None, EXACT),  # unreadable
    ])
    def test_it_is_refused_when_it_would_not_settle_the_track(self, previous, rekordbox, serato, offset):
        assert self.keep(previous, rekordbox, serato, offset) is None


class TestRecordJournal:
    @pytest.fixture(autouse=True)
    def home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CUEBRIDGE_HOME", str(tmp_path))
        return tmp_path

    def test_undo_puts_back_what_was_there_and_leaves_other_tracks(self):
        save_records({"old": ONE_HOT, "other": TrackRecord()})
        journal = apply_changes({"old": kept((0, 68)), "new": kept((1, 70))})

        assert latest_journal() == journal
        assert sorted(undo_changes(journal).restored) == ["new", "old"]
        assert "new" in load_records()  # a dry run wrote nothing

        undo_changes(journal, dry_run=False)

        assert load_records() == {"old": ONE_HOT, "other": TrackRecord()}
        assert sorted(undo_changes(journal, dry_run=False).already_undone) == ["new", "old"]

    def test_a_record_changed_since_is_left_alone(self):
        first = apply_changes({"a": kept((0, 68))})
        apply_changes({"a": kept((0, 90))})

        assert undo_changes(first, dry_run=False).left_alone == ("a",)
        assert load_records() == {"a": kept((0, 90))}

    def test_a_damaged_record_stops_a_change_before_anything_is_written(self, home):
        record_path().write_text("junk")

        with pytest.raises(SyncRecordError):
            apply_changes({"a": kept((0, 68))})

        assert record_path().read_text() == "junk" and latest_journal() is None


def apply(result, rekordbox, serato):
    """What the two programs would hold after the plan, as a writer would carry it out."""
    hots = {c.cueIndex: c.timeMs for c in rekordbox if c.cueType == "hotcue"}
    others = [c for c in rekordbox if c.cueType != "hotcue"]
    after = dict(serato)

    for change in result.changes:  # every slot being left goes first, so relocations can't collide
        if change.side == two_way.SERATO and change.kind in (two_way.REMOVE, two_way.RELOCATE):
            del after[change.old_slot if change.kind == two_way.RELOCATE else change.slot]

    for change in result.changes:
        target = after if change.side == two_way.SERATO else hots

        if change.kind != two_way.REMOVE:
            target[change.slot] = change.ms
        elif change.side == two_way.REKORDBOX:
            del hots[change.slot]

    return [hot(s, ms) for s, ms in hots.items()] + others, after


@pytest.mark.parametrize("offset", [EXACT, MP3, ESTIMATED])
def test_after_any_edits_a_second_sync_changes_nothing(offset):
    random_ = random.Random(1234)
    times = range(1000, 40000, 500)  # far enough apart that tolerance can't confuse two cues
    applied = 0

    for _ in range(3000):
        previous, rekordbox, serato = TrackRecord(), [], {}

        for _round in range(4):
            for _edit in range(random_.randint(1, 3)):
                slot, ms = random_.randrange(8), random_.choice(times)
                hots = [c for c in rekordbox if c.cueType == "hotcue" and c.cueIndex != slot]
                rest = [c for c in rekordbox if c.cueType != "hotcue"]
                kind = random_.choice(["hot", "unhot", "memory", "unmemory", "serato", "unserato"])

                if kind in ("hot", "unhot"):
                    rekordbox = rest + hots + ([hot(slot, ms)] if kind == "hot" else [])
                elif kind == "memory":
                    rekordbox = [*rekordbox, memory(ms)]
                elif kind == "unmemory" and any(c.cueType == "memory" for c in rest):
                    gone = random_.choice([c for c in rest if c.cueType == "memory"])
                    rekordbox = [c for c in rekordbox if c is not gone]
                elif kind == "serato":
                    serato = {**serato, slot: ms}
                elif kind == "unserato":
                    serato = {k: v for k, v in serato.items() if k != slot}

            result = plan(previous, rekordbox, serato, offset)

            if result.status == two_way.NEEDS_CHOICE:
                break

            rekordbox, serato = apply(result, rekordbox, serato)
            previous = result.record
            again = plan(previous, rekordbox, serato, offset)
            applied += 1

            assert (again.status, again.changes, again.record) == (two_way.IN_SYNC, (), previous)
            assert {p.slot: p.serato_ms for p in previous.pairs} == serato  # every Serato cue is accounted for

    assert applied > 3000  # the check ran on plenty of plans, not only on ones held for a choice


class TestRecordFile:
    @pytest.fixture(autouse=True)
    def home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CUEBRIDGE_HOME", str(tmp_path))
        return tmp_path

    def test_it_round_trips_and_keeps_agreed_emptiness_apart_from_no_record(self, home):
        records = {"a": ONE_HOT, "b": TrackRecord()}

        assert load_records() == {}
        assert save_records(records) == home / "sync-record.json"
        assert load_records() == records

    @pytest.mark.parametrize("text", [
        "", "not json", "[]", '{"version": 99, "tracks": {}}', '{"version": 1}',
        '{"version": 1, "tracks": {"a": {"pairs": [{"slot": 0}], "serato_only": []}}}',
        '{"version": 1, "tracks": {"a": {"pairs": []}}}',
        '{"version": 1, "tracks": {"a": {"pairs": [], "serato_only": [{"slot": 0, "serato_ms": "1"}]}}}',
        '{"version": 1, "tracks": {"a": {"serato_only": [], "pairs": [{"origin": "hotcue", "slot": 0, "rekordbox_ms": "1", "serato_ms": 1}]}}}',
    ])
    def test_a_damaged_file_is_refused_not_read_as_empty(self, text):
        record_path().write_text(text)

        with pytest.raises(SyncRecordError):
            load_records()

    def test_an_invalid_record_leaves_the_old_file_alone(self):
        save_records({"a": ONE_HOT})

        with pytest.raises(SyncRecordError):
            save_records({"a": record((HOT, 0, 1, 1), (MEMORY, 0, 2, 2))})

        assert load_records() == {"a": ONE_HOT}


def test_kept_slots_lists_only_tracks_with_kept_cues():
    from cuebridge.services.cues.sync_record import CuePair, SeratoCue, TrackRecord, kept_slots

    records = {
        "a": TrackRecord((CuePair("hotcue", 0, 1, 1),), (SeratoCue(2, 500), SeratoCue(4, 900))),
        "b": TrackRecord((CuePair("hotcue", 0, 1, 1),)),
    }

    assert kept_slots(records) == {"a": frozenset({2, 4})}
