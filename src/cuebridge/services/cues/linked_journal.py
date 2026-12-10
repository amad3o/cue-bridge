"""One journal that points at the journals of a two-way change, so a single undo can reverse all of it.

A change can touch Rekordbox's database (the cue edit journal), the audio files (the Serato writer's journal) and
CueBridge's sync record (the record's journal). This file only links them; each keeps its own safeguards. The undo
order matters: the record goes first, because a record that remembers less is always safe (the next report asks
again), while a record that says "in sync" over cues that were put back would be wrong. Then the audio files, then
Rekordbox.
"""

import json
from datetime import datetime
from pathlib import Path

from cuebridge.services.cues.sync_record import SyncRecordError, _write_json, journal_dir

PREFIX = "two-way"
VERSION = 1


def save(audio: Path | None, record: Path | None, rekordbox: Path | None = None, both_ways: bool = False) -> Path:
    """Write a link to these journals (any may be None if that part wasn't written).

    `both_ways` marks a run that carried edits between the programs: its undo also puts the other program back.
    """
    directory = journal_dir()
    directory.mkdir(parents=True, exist_ok=True)
    stamp, counter = f"{datetime.now():%Y%m%d-%H%M%S}", 0

    while (path := directory / f"{PREFIX}-{stamp}-{counter:02d}.json").exists():
        counter += 1

    _write_json(path, {
        "version": VERSION,
        "audio": str(audio) if audio else None,
        "record": str(record) if record else None,
        "rekordbox": str(rekordbox) if rekordbox else None,
        "bothWays": both_ways,
    })
    return path


def latest() -> Path | None:
    files = sorted(journal_dir().glob(f"{PREFIX}-*.json"))
    return files[-1] if files else None


def read(path: Path) -> tuple[Path | None, Path | None, Path | None]:
    """The audio journal, the record journal and the Rekordbox journal this one links (an older link has no third)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))

        if data["version"] != VERSION:
            raise SyncRecordError(f"{path} has a version this tool doesn't know.")

        return tuple(Path(data[key]) if data.get(key) else None for key in ("audio", "record", "rekordbox"))
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SyncRecordError(f"{path} isn't a readable two-way journal: {error!r}") from None


def is_both_ways(path: Path) -> bool:
    """Whether this run's undo should also put back the program the run didn't write."""
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("bothWays") is True
    except (OSError, ValueError):
        return False
