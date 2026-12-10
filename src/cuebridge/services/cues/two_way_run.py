"""Plan one run of the two-way sync: what to write to Rekordbox and to Serato, for tracks that can be synced without
asking.

Nothing is written here. A track goes in only if both of its sides can take their part: if Rekordbox refuses its edits
or Serato's file can't be planned, the track is left out whole, so a run never changes one program and then finds the
other can't follow. The record is saved by the caller, after both sides have been read back.
"""

from collections import Counter
from dataclasses import dataclass, field

from cuebridge.models import Track
from cuebridge.services.compare.two_way_report import CHANGES, TrackStanding
from cuebridge.services.cues import two_way
from cuebridge.services.cues.sync_record import HOT
from cuebridge.services.rekordbox import cue_edits, db_library
from cuebridge.services.rekordbox.db import DbSnapshot
from cuebridge.services.serato import sync as serato_sync

# Hot cue slot (0 is A) to the kind Rekordbox stores it under.
SLOT_KINDS = {slot: kind for kind, slot in db_library.HOT_CUE_SLOTS.items()}


class Unsupported(Exception):
    """A planned change that this writer doesn't make."""


def rekordbox_edits(track: Track, plan: two_way.TrackPlan) -> cue_edits.TrackEdits | None:
    """The plan's Rekordbox-side changes as edits, or None if there are none."""
    edits = []

    for change in plan.changes:
        if change.side != two_way.REKORDBOX:
            continue

        if change.origin != HOT or change.slot not in SLOT_KINDS:
            raise Unsupported("it would change a Rekordbox memory cue or an unsupported slot")

        kind = SLOT_KINDS[change.slot]

        if change.kind == two_way.ADD:
            edits.append(cue_edits.CueEdit(cue_edits.ADD, kind, ms=change.ms))
        elif change.kind == two_way.MOVE:
            edits.append(cue_edits.CueEdit(cue_edits.MOVE, kind, ms=change.ms, old_ms=change.old_ms))
        elif change.kind == two_way.REMOVE:
            edits.append(cue_edits.CueEdit(cue_edits.REMOVE, kind, old_ms=change.old_ms))
        else:
            raise Unsupported(f"it would {change.kind} a Rekordbox cue")

    return cue_edits.TrackEdits(track.trackId, track.trackTitle, track.artist, tuple(edits)) if edits else None


def serato_cues(plan: two_way.TrackPlan) -> dict[int, int] | None:
    """Exactly the cues Serato's file should hold afterwards (slot to ms), or None if no Serato cue changes."""
    if not any(c.side == two_way.SERATO for c in plan.changes):
        return None

    return {p.slot: p.serato_ms for p in plan.record.pairs} | {c.slot: c.serato_ms for c in plan.record.serato_only}


def plan_each(snapshot: DbSnapshot, wanted: list[cue_edits.TrackEdits]) -> cue_edits.EditPlan:
    """Plan the Rekordbox edits one track at a time, so a refusal names its own track."""
    result = cue_edits.EditPlan()

    for track in wanted:
        one = cue_edits.plan_edits(snapshot, [track])
        result.tracks += one.tracks
        result.refused += one.refused

    return result


@dataclass
class RunPlan:
    included: list[TrackStanding] = field(default_factory=list)
    rekordbox_edits: list[cue_edits.TrackEdits] = field(default_factory=list)
    serato: serato_sync.SyncPlan = field(default_factory=lambda: serato_sync.SyncPlan((), 0, 0))
    left_out: list[tuple[str, str, str]] = field(default_factory=list)  # (track ID, title, why)

    @property
    def counts(self) -> dict[str, Counter]:
        """What would be added, moved and removed in each program, over the tracks in the run."""
        result = {two_way.REKORDBOX: Counter(), two_way.SERATO: Counter()}

        for standing in self.included:
            for change in standing.plan.changes:
                result[change.side]["move" if change.kind in (two_way.MOVE, two_way.RELOCATE) else change.kind] += 1

        return result

    @property
    def total_changes(self) -> int:
        return sum(sum(c.values()) for c in self.counts.values())

    @property
    def check_by_hand(self) -> list[TrackStanding]:
        return [s for s in self.included if any(c.check_by_hand for c in s.plan.changes)]


def build_run(
    tracks: list[Track],
    standings: list[TrackStanding],
    snapshot: DbSnapshot,
    moved_files: dict[str, str] | None = None,
    track_ids: list[str] | None = None,
) -> RunPlan:
    """The tracks the report says can be synced, minus any a program would refuse. `track_ids` only narrows."""
    by_id = {t.trackId: t for t in tracks}
    wanted = set(track_ids) if track_ids is not None else None  # an empty list means no tracks, never all of them
    candidates = [s for s in standings if s.status == CHANGES and (wanted is None or s.track_id in wanted)]
    run = RunPlan()
    out: dict[str, tuple[str, str]] = {}
    edits: dict[str, cue_edits.TrackEdits] = {}
    serato_wanted: dict[str, dict[int, int]] = {}

    for standing in candidates:
        label = standing.title or standing.track_id

        try:
            found = rekordbox_edits(by_id[standing.track_id], standing.plan)
        except Unsupported as error:
            out[standing.track_id] = (label, str(error))
            continue

        if found:
            edits[standing.track_id] = found

        if (cues := serato_cues(standing.plan)) is not None:
            serato_wanted[standing.track_id] = cues

    for track_id, track_edits in edits.items():
        refused = cue_edits.plan_edits(snapshot, [track_edits]).refused

        if refused:
            out.setdefault(track_id, (refused[0][0], f"Rekordbox: {refused[0][1]}"))

    serato_plan = serato_sync.plan_exact_cues(
        [by_id[i] for i in serato_wanted if i not in out], serato_wanted, moved_files
    )

    for item in serato_plan.with_status("skip"):
        out.setdefault(item.track_id, (item.title or item.track_id, f"Serato: {item.reason}"))

    run.included = [s for s in candidates if s.track_id not in out]
    run.rekordbox_edits = [e for track_id, e in edits.items() if track_id not in out]
    run.serato = serato_sync.SyncPlan(
        tuple(i for i in serato_plan.items if i.track_id not in out), loops_ignored=0, not_planned=0
    )
    run.left_out = [(track_id, label, why) for track_id, (label, why) in out.items()]
    return run
