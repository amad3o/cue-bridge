"""Where a two-way cue sync would stand for each track. Read-only: no audio file, database or sync record is written.

It runs the two-way planner (`cues/two_way.py`) on what the two programs hold now, against the sync record if there
is one. Until something saves a record, every track is judged as a first sync.
"""

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from cuebridge.models import Track
from cuebridge.services.cues import two_way
from cuebridge.services.cues.cue_timing import refine_with_beat_grids, timing_offset, to_serato_ms
from cuebridge.services.cues.sync_record import TrackRecord
from cuebridge.services.serato.tags import NoCueTag, UnsupportedFileError, read_cue_slots, why_it_may_have_cues

# How a track stands.
AGREE = "agree"  # both have cues, and nothing would change
NO_CUES = "no_cues"  # none in either
SERATO_ONLY_KEPT = "serato_only_kept"  # in sync, with cues the user chose to keep only in Serato
CHANGES = "changes"  # could be synced without asking
NEEDS_CHOICE = "needs_choice"
NO_SERATO_TAG = "no_serato_tag"  # Rekordbox has cues, and the file has no Serato cue tag
UNREADABLE = "unreadable"

# For a track that needs a choice: what its unexplained cues look like.
ONLY_SERATO = "only_serato_has_extra_cues"
ONLY_REKORDBOX = "only_rekordbox_has_extra_cues"
ONLY_MEMORY = "only_memory_cues_missing_from_serato"
SAME_SLOT = "same_slot_different_time"
BOTH = "different_extra_cues_on_both"
OTHER = "other"


@dataclass(frozen=True)
class TrackStanding:
    track_id: str
    title: str | None
    artist: str | None
    status: str
    path: Path | None = None
    reason: str | None = None  # why it is unreadable
    pattern: str | None = None  # for NEEDS_CHOICE
    plan: two_way.TrackPlan | None = None
    # For SAME_SLOT: slot (0-7) -> Serato's ms minus what Rekordbox's time implies.
    slot_gaps: tuple[tuple[int, int], ...] = ()
    timing: str | None = None  # "measured", "estimated" or "unverified"
    # The record to save if the track's choices are all answered "keep only in Serato"; None if that can't settle it.
    keepable: TrackRecord | None = None


@dataclass
class Report:
    items: list[TrackStanding] = field(default_factory=list)

    @property
    def counts(self) -> Counter:
        return Counter(i.status for i in self.items)

    @property
    def patterns(self) -> Counter:
        return Counter(i.pattern for i in self.items if i.pattern)

    @property
    def unreadable_reasons(self) -> Counter:
        return Counter(i.reason for i in self.items if i.status == UNREADABLE)


def _pattern(plan: two_way.TrackPlan) -> str:
    reasons = {c.reason for c in plan.choices}

    if reasons != {two_way.FIRST_SYNC_DIFFERENCE}:
        return OTHER

    rekordbox = [c for c in plan.choices if c.side == two_way.REKORDBOX]
    serato = [c for c in plan.choices if c.side == two_way.SERATO]

    if {c.slot for c in rekordbox if c.slot is not None} & {c.slot for c in serato}:
        return SAME_SLOT

    if not rekordbox:
        return ONLY_SERATO

    if serato:
        return BOTH

    return ONLY_MEMORY if all(c.slot is None for c in rekordbox) else ONLY_REKORDBOX


def _file_of(track: Track, moved_files: dict[str, str]) -> str | None:
    if track.filePath and track.trackId in moved_files and not Path(track.filePath).is_file():
        return moved_files[track.trackId]

    return track.filePath


def _standing(track: Track, path: str | None, record: TrackRecord | None) -> TrackStanding:
    def result(status: str, **extra) -> TrackStanding:
        return TrackStanding(
            track.trackId, track.trackTitle, track.artist, status, Path(path) if path else None, **extra
        )

    if not path:
        return result(UNREADABLE, reason="the track has no file path")

    file_path = Path(path)

    if not file_path.is_absolute():
        return result(UNREADABLE, reason="not a local file (a streaming track)")

    if file_path.suffix.lower() not in (".mp3", ".wav"):
        return result(UNREADABLE, reason=f"{file_path.suffix.lower() or 'extensionless'} files aren't supported yet")

    if not file_path.is_file():
        return result(UNREADABLE, reason="the file wasn't found")

    try:
        slots = read_cue_slots(file_path)
    except NoCueTag:
        if record is not None and (record.pairs or record.serato_only):
            return result(UNREADABLE, reason="its Serato cue tag has gone since the last sync")

        if track.cues:
            return result(NO_SERATO_TAG)

        doubt = why_it_may_have_cues(str(file_path))
        return result(UNREADABLE, reason=doubt) if doubt else result(NO_CUES)
    except UnsupportedFileError as error:
        return result(UNREADABLE, reason=str(error))

    try:
        offset = refine_with_beat_grids(timing_offset(file_path), file_path, track.firstBeatMs)
        plan = two_way.plan_track(record, track.cues, slots, offset)
    except OSError:
        return result(UNREADABLE, reason="the file couldn't be read")

    extra = {"plan": plan, "timing": offset.confidence}

    if plan.status == two_way.CHANGES:
        return result(CHANGES, **extra)

    if plan.status == two_way.IN_SYNC:
        if plan.record.serato_only:
            return result(SERATO_ONLY_KEPT, **extra)

        return result(AGREE if plan.record.pairs else NO_CUES, **extra)

    pattern = _pattern(plan)
    gaps = ()

    if pattern == SAME_SLOT:
        hot = {c.cueIndex: c.timeMs for c in track.cues if c.cueType == "hotcue"}
        unexplained = {c.slot for c in plan.choices if c.side == two_way.SERATO}
        gaps = tuple(
            (slot, slots[slot] - to_serato_ms(hot[slot], offset))
            for slot in sorted(unexplained & hot.keys())
        )

    keepable = two_way.keep_in_serato(record, track.cues, slots, offset)

    return result(NEEDS_CHOICE, pattern=pattern, slot_gaps=gaps, keepable=keepable, **extra)


def build_report(
    tracks: list[Track],
    records: dict[str, TrackRecord],
    moved_files: dict[str, str] | None = None,
    incomplete: frozenset[str] = frozenset(),
) -> Report:
    """`incomplete` holds IDs of tracks whose Rekordbox cues weren't all read: they are never planned."""
    moved_files = moved_files or {}
    paths = {t.trackId: _file_of(t, moved_files) for t in tracks}
    # Two library rows on one file would each be planned against the same Serato cues.
    users = Counter(paths[t.trackId] for t in tracks if paths[t.trackId])
    report = Report()

    for track in tracks:
        path = paths[track.trackId]
        reason = None

        if track.trackId in incomplete:
            reason = "it has a Rekordbox cue that couldn't be read from the database"
        elif path and users[path] > 1:
            reason = "more than one Rekordbox track uses this file"

        if reason:
            report.items.append(TrackStanding(
                track.trackId, track.trackTitle, track.artist, UNREADABLE, Path(path) if path else None, reason
            ))
        else:
            report.items.append(_standing(track, path, records.get(track.trackId)))

    return report
