"""Undo a two-way run in both programs, not only in the one the run wrote.

A run carries an edit made in one program to the other. Reversing only what the run wrote would leave the program the
user edited as it is, and the two would disagree. So an undo also puts the other program back: for each cue the run's
record change was about, the program the run did NOT write is returned to the value the earlier record holds.

It only does so for a cue that still holds exactly what the run left. A cue changed since is left alone, and its track is
reported, never guessed at.
"""

from dataclasses import dataclass
from pathlib import Path

from cuebridge.models import Cue, Track
from cuebridge.services.cues.sync_record import HOT, MEMORY, TrackRecord
from cuebridge.services.cues.two_way_run import SLOT_KINDS
from cuebridge.services.rekordbox import cue_edits
from cuebridge.services.serato.tags import NoCueTag, UnsupportedFileError, read_cue_slots


@dataclass(frozen=True)
class Revert:
    edits: tuple[cue_edits.CueEdit, ...] = ()  # to make in Rekordbox
    serato: dict[int, int] | None = None  # the exact set of Serato cues (slot to ms), if something must change
    problem: str | None = None  # why this track was left alone


def plan_revert(
    before: TrackRecord | None,
    after: TrackRecord | None,
    rekordbox: list[Cue],
    serato: dict[int, int],
    fix_rekordbox: bool,
    fix_serato: bool,
) -> Revert:
    """What to change so each program (that the run didn't write) holds `before` again, where it still holds `after`."""
    if before is None or after is None:
        return Revert(problem="there was no earlier record to go back to")

    edits, desired, changed = [], dict(serato), False

    if fix_rekordbox:
        found = _rekordbox_edits(before, after, rekordbox)

        if isinstance(found, str):
            return Revert(problem=found)

        edits = found

    if fix_serato:
        found = _serato_cues(before, after, serato)

        if isinstance(found, str):
            return Revert(problem=found)

        desired, changed = found

    return Revert(tuple(edits), desired if changed else None)


def _rekordbox_edits(before: TrackRecord, after: TrackRecord, cues: list[Cue]) -> list[cue_edits.CueEdit] | str:
    old = {p.slot: p.rekordbox_ms for p in before.pairs if p.origin == HOT}
    new = {p.slot: p.rekordbox_ms for p in after.pairs if p.origin == HOT}
    now = {c.cueIndex: c.timeMs for c in cues if c.cueType == "hotcue" and c.cueIndex is not None}
    loops = {c.cueIndex for c in cues if c.cueType == "loop" and c.cueIndex is not None}
    memory_now = {c.timeMs for c in cues if c.cueType == "memory"}
    edits = []
    moved_away = "a Rekordbox cue has changed since, so it was left alone"

    for slot in sorted(old.keys() | new.keys()):
        was, left, here = old.get(slot), new.get(slot), now.get(slot)

        if was == left:
            continue

        kind = SLOT_KINDS[slot]

        if was is None:  # the run added it: take it away again
            if here == left:
                edits.append(cue_edits.CueEdit(cue_edits.REMOVE, kind, old_ms=left))
            elif here is not None:
                return moved_away
        elif left is None:  # the run deleted it: put it back
            if here is None:
                if slot in loops:
                    return "Rekordbox now has a loop in the slot of the cue to put back"

                edits.append(cue_edits.CueEdit(cue_edits.ADD, kind, ms=was))
            elif here != was:
                return moved_away
        elif here == left:  # the run moved it: move it back
            edits.append(cue_edits.CueEdit(cue_edits.MOVE, kind, ms=was, old_ms=left))
        elif here != was:
            return moved_away

    old_memory = {p.rekordbox_ms for p in before.pairs if p.origin == MEMORY}
    new_memory = {p.rekordbox_ms for p in after.pairs if p.origin == MEMORY}
    edits += [cue_edits.CueEdit(cue_edits.REMOVE, 0, old_ms=ms) for ms in sorted(new_memory - old_memory) if ms in memory_now]
    edits += [cue_edits.CueEdit(cue_edits.ADD, 0, ms=ms) for ms in sorted(old_memory - new_memory) if ms not in memory_now]
    return edits


def _serato_cues(before: TrackRecord, after: TrackRecord, now: dict[int, int]) -> tuple[dict[int, int], bool] | str:
    old = {p.slot: p.serato_ms for p in before.pairs}
    new = {p.slot: p.serato_ms for p in after.pairs}
    desired, changed = dict(now), False

    for slot in sorted(old.keys() | new.keys()):
        was, left, here = old.get(slot), new.get(slot), now.get(slot)

        if was == left:
            continue

        if was is None:  # the run added it: take it away again
            if here == left:
                del desired[slot]
                changed = True
            elif here is not None:
                return "a Serato cue has changed since, so it was left alone"
        elif here == left:  # the run deleted it (nothing there) or moved it: put it back as it was
            desired[slot] = was
            changed = True
        elif here != was:
            return "a Serato cue has changed since, so it was left alone"

    return desired, changed


def build_reverts(
    changes: dict[str, tuple[TrackRecord | None, TrackRecord | None]],
    tracks: dict[str, Track],
    written_rekordbox: set[str],
    written_files: set[Path],
) -> tuple[dict[str, Revert], list[tuple[str, str]]]:
    """A revert for each track whose record is being put back, and the tracks that had to be left alone."""
    found: dict[str, Revert] = {}
    left_alone: list[tuple[str, str]] = []

    for track_id, (before, after) in changes.items():
        track = tracks.get(track_id)
        label = (track.trackTitle if track else None) or track_id

        if track is None or not track.filePath:
            left_alone.append((label, "the track isn't in Rekordbox any more"))
            continue

        path = Path(track.filePath)
        fix_rekordbox, fix_serato = track_id not in written_rekordbox, path not in written_files

        if not (fix_rekordbox or fix_serato):
            continue

        try:
            slots = read_cue_slots(path) if fix_serato else {}
        except (NoCueTag, UnsupportedFileError, OSError) as error:
            left_alone.append((label, f"Serato's cues couldn't be read: {error}"))
            continue

        revert = plan_revert(before, after, track.cues, slots, fix_rekordbox, fix_serato)

        if revert.problem:
            left_alone.append((label, revert.problem))
        elif revert.edits or revert.serato is not None:
            found[track_id] = revert

    return found, left_alone
