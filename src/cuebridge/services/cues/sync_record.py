"""What Rekordbox and Serato agreed on at the last two-way sync.

Comparing only the two current states can't tell a cue added in one program from one deleted in the other. This
record can. It keeps each program's own time for every cue, so "has this side changed?" is an exact comparison and
timing corrections are only ever applied to a cue being carried across, never over and over. It also remembers the
Serato cues the user chose to leave only in Serato.

It is not a copy of the library: only cue slots and times. Save a track's record only when what it says is true now:
nothing left to apply, or after both sides have been read back and match it. The only thing that saves one so far is
the choice to keep cues in Serato (`apply_changes`), which is journalled and can be undone.
"""

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from cuebridge.services.rekordbox.db import cuebridge_home
from cuebridge.services.rekordbox.service import LibraryError

VERSION = 1

HOT = "hotcue"
MEMORY = "memory"  # a Serato cue that stands for a Rekordbox memory cue


class SyncRecordError(LibraryError):
    """The record exists but can't be trusted."""


@dataclass(frozen=True)
class CuePair:
    origin: str  # HOT or MEMORY: what the cue is in Rekordbox
    slot: int  # Serato's slot, 0-7; for a hot cue also Rekordbox's
    rekordbox_ms: int
    serato_ms: int


@dataclass(frozen=True)
class SeratoCue:
    """A cue the user chose to leave only in Serato."""

    slot: int
    serato_ms: int


@dataclass(frozen=True)
class TrackRecord:
    pairs: tuple[CuePair, ...] = ()  # empty means "agreed that nothing is shared", unlike having no record
    serato_only: tuple[SeratoCue, ...] = ()


def record_path() -> Path:
    return cuebridge_home() / "sync-record.json"


def load_records(path: Path | None = None) -> dict[str, TrackRecord]:
    """Track ID to record; empty if there is no file yet.

    A file that can't be understood raises instead of counting as empty, so it is never silently replaced.
    """
    path = path or record_path()

    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as error:
        raise SyncRecordError(f"The sync record at {path} can't be read: {error}") from None

    try:
        data = json.loads(text)

        if data["version"] != VERSION:
            raise SyncRecordError(f"The sync record at {path} has a version this tool doesn't know.")

        records = {track_id: _from_json(entry) for track_id, entry in data["tracks"].items()}
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise SyncRecordError(f"The sync record at {path} is damaged: {error!r}") from None

    for record in records.values():
        _check(record, path)

    return records


def kept_slots(records: dict[str, TrackRecord]) -> dict[str, frozenset[int]]:
    """Track ID to the Serato slots (0-7) the user chose to keep only in Serato."""
    return {t: frozenset(c.slot for c in r.serato_only) for t, r in records.items() if r.serato_only}


def _to_json(record: TrackRecord) -> dict:
    return {"pairs": [asdict(p) for p in record.pairs], "serato_only": [asdict(c) for c in record.serato_only]}


def _from_json(entry: dict) -> TrackRecord:
    return TrackRecord(
        tuple(CuePair(**pair) for pair in entry["pairs"]),
        tuple(SeratoCue(**cue) for cue in entry["serato_only"]),
    )


def _check(record: TrackRecord, path: Path) -> None:
    slots = [p.slot for p in record.pairs] + [c.slot for c in record.serato_only]
    numbers = [v for p in record.pairs for v in (p.slot, p.rekordbox_ms, p.serato_ms)]
    numbers += [v for c in record.serato_only for v in (c.slot, c.serato_ms)]
    valid = all(p.origin in (HOT, MEMORY) for p in record.pairs) and all(type(v) is int and v >= 0 for v in numbers)

    if not valid or len(set(slots)) != len(slots):
        raise SyncRecordError(f"The sync record at {path} is damaged: a track has invalid or repeated cue slots.")


def save_records(records: dict[str, TrackRecord], path: Path | None = None) -> Path:
    """Replace the whole record file in one step."""
    path = path or record_path()

    for record in records.values():
        _check(record, path)

    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(path, {"version": VERSION, "tracks": {k: _to_json(v) for k, v in records.items()}})
    return path


def _write_json(path: Path, data: dict) -> None:
    temporary = path.with_name(path.name + ".tmp")

    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1)
        handle.flush()
        os.fsync(handle.fileno())

    os.replace(temporary, path)


# ---------------------------------------------------------------------------
# Journalled changes
# ---------------------------------------------------------------------------

JOURNAL_PREFIX = "sync-record"


def journal_dir() -> Path:
    return cuebridge_home() / "undo"


def latest_journal() -> Path | None:
    files = sorted(journal_dir().glob(f"{JOURNAL_PREFIX}-*.json"))
    return files[-1] if files else None


def apply_changes(changes: dict[str, TrackRecord]) -> Path:
    """Save these tracks' records, with a journal written first and a read-back afterwards."""
    before = load_records()
    after = {**before, **changes}

    for record in changes.values():
        _check(record, record_path())

    directory = journal_dir()
    directory.mkdir(parents=True, exist_ok=True)
    # A fixed-width counter keeps the names in chronological order when sorted as text.
    stamp, counter = f"{datetime.now():%Y%m%d-%H%M%S}", 0

    while (journal := directory / f"{JOURNAL_PREFIX}-{stamp}-{counter:02d}.json").exists():
        counter += 1

    _write_json(journal, {
        "version": VERSION,
        "tracks": {
            track_id: {
                "before": _to_json(before[track_id]) if track_id in before else None,
                "after": _to_json(record),
            }
            for track_id, record in changes.items()
        },
    })
    save_records(after)

    if load_records() != after:
        raise SyncRecordError(f"The sync record didn't read back as saved. The earlier values are in {journal}.")

    return journal


@dataclass(frozen=True)
class UndoOutcome:
    restored: tuple[str, ...]  # track IDs put back as they were
    already_undone: tuple[str, ...]
    left_alone: tuple[str, ...]  # their record has changed since
    # For each restored track: the record it had before the run and the one the run saved.
    changes: dict[str, tuple[TrackRecord | None, TrackRecord | None]] = field(default_factory=dict)


def undo_changes(journal: Path, dry_run: bool = True) -> UndoOutcome:
    """Put back the records a journal replaced, only for tracks whose record is still what it saved."""
    try:
        data = json.loads(journal.read_text(encoding="utf-8"))

        if data["version"] != VERSION:
            raise SyncRecordError(f"{journal} has a version this tool doesn't know.")

        entries = {
            track_id: tuple(None if e[key] is None else _from_json(e[key]) for key in ("before", "after"))
            for track_id, e in data["tracks"].items()
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise SyncRecordError(f"{journal} isn't a readable sync record journal: {error!r}") from None

    records = load_records()
    restored, already, left, changes = [], [], [], {}

    for track_id, (before, after) in entries.items():
        current = records.get(track_id)

        if current == before:
            already.append(track_id)
        elif current != after:
            left.append(track_id)
        else:
            restored.append(track_id)
            changes[track_id] = (before, after)

            if before is None:
                del records[track_id]
            else:
                records[track_id] = before

    if restored and not dry_run:
        save_records(records)

    return UndoOutcome(tuple(restored), tuple(already), tuple(left), changes)
