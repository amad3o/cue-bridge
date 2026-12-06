"""Settle a two-way conflict by letting Rekordbox win, and remember the result.

The audio files are written by the one-way sync (`serato/sync.py`). This only works out what to remember afterwards,
and only from what the file really holds once it has been written and read back.
"""

from pathlib import Path

from cuebridge.models import Track
from cuebridge.services.cues import two_way
from cuebridge.services.cues.cue_timing import refine_with_beat_grids, timing_offset
from cuebridge.services.cues.sync_record import TrackRecord
from cuebridge.services.serato.tags import NoCueTag, UnsupportedFileError, read_cue_slots


def record_after_write(track: Track, path: Path) -> TrackRecord | None:
    """The record to save for a track whose file was just written, or None if it isn't settled.

    The file is read again and planned against Rekordbox's cues as a first sync, so it only says what is true now:
    if anything would still change or need a choice (the one-way sync and the planner can place memory cues in
    different slots), nothing is remembered and the track stays reported.
    """
    try:
        slots = read_cue_slots(path)
        offset = refine_with_beat_grids(timing_offset(path), path, track.firstBeatMs)
    except (NoCueTag, UnsupportedFileError, OSError):
        return None

    plan = two_way.plan_track(None, track.cues, slots, offset)
    return plan.record if plan.status == two_way.IN_SYNC else None
