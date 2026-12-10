"""Add, move and remove cues on tracks that already have cues in Rekordbox's database.

The other cue writers (`cue_writes.py`) only add to a track. Two-way sync also has to carry an edit or a deletion made
in Serato, so this one changes what is there. It follows the same safeguards: Rekordbox closed, a verified backup, a
journal, read-back with an immediate restore on any difference, and undo.

Only plain cues are touched. A cue that is a loop is refused, and so is a plan that wants a hot cue slot that is taken.
A track with any refused edit is left out whole, so a track is never half-changed.

Undo puts a track's cue rows back exactly as they were, but only if its cues are still as this run left them.
"""

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from cuebridge.services.rekordbox.db import (
    JOURNAL_VERSION,
    ApplyResult,
    Backend,
    DatabaseError,
    DbCue,
    DbSnapshot,
    UndoResult,
    _backup_database,
    _journal_path,
    _require_rekordbox_closed,
    _restore,
    _save_journal,
    cuebridge_home,
    read_snapshot,
)

EDIT_JOURNALS = "rekordbox-cue-edits"

ADD = "add"
MOVE = "move"
REMOVE = "remove"


@dataclass(frozen=True)
class CueEdit:
    op: str
    kind: int  # as Rekordbox stores it: 0 memory, 1 and up hot cues (1 is A)
    ms: int | None = None  # the time afterwards (ADD, MOVE)
    old_ms: int | None = None  # the time now (MOVE, REMOVE)


@dataclass(frozen=True)
class TrackEdits:
    content_id: str
    title: str | None
    artist: str | None
    edits: tuple[CueEdit, ...]


@dataclass(frozen=True)
class ResolvedTrack:
    content_id: str
    title: str | None
    artist: str | None
    adds: tuple[tuple[int, int], ...]  # (kind, ms)
    moves: tuple[tuple[str, int, int, int], ...]  # (cue id, kind, old ms, new ms)
    removes: tuple[tuple[str, int, int], ...]  # (cue id, kind, old ms)


@dataclass
class EditPlan:
    tracks: list[ResolvedTrack] = field(default_factory=list)
    refused: list[tuple[str, str]] = field(default_factory=list)  # (track, why)

    @property
    def cue_count(self) -> int:
        return sum(len(t.adds) + len(t.moves) + len(t.removes) for t in self.tracks)


def plan_edits(snapshot: DbSnapshot, wanted: list[TrackEdits]) -> EditPlan:
    """Match each wanted edit to the cue it means. Anything unclear refuses its whole track."""
    plan = EditPlan()
    known = {c.id for c in snapshot.contents}

    for track in wanted:
        label = track.title or track.content_id
        mine = [c for c in snapshot.cues if c.content_id == track.content_id]
        why = _refusal(track, mine, track.content_id in known)

        if why:
            plan.refused.append((label, why))
            continue

        adds, moves, removes = [], [], []

        for edit in track.edits:
            if edit.op == ADD:
                adds.append((edit.kind, edit.ms))
                continue

            (cue,) = [c for c in mine if c.kind == edit.kind and c.position_ms == edit.old_ms]
            (moves if edit.op == MOVE else removes).append(
                (cue.id, cue.kind, cue.position_ms, edit.ms) if edit.op == MOVE else (cue.id, cue.kind, cue.position_ms)
            )

        plan.tracks.append(ResolvedTrack(track.content_id, track.title, track.artist, tuple(adds), tuple(moves), tuple(removes)))

    return plan


def _refusal(track: TrackEdits, mine: list[DbCue], present: bool) -> str | None:
    if not present:
        return "the track isn't in the database"

    if not track.edits:
        return "there is nothing to change"

    taken = {c.kind for c in mine if c.kind > 0}
    touched: set[tuple[int, int | None]] = set()

    for edit in track.edits:
        if edit.op not in (ADD, MOVE, REMOVE) or (edit.op != REMOVE and (edit.ms is None or edit.ms < 0)):
            return "an edit has no valid time"

        if edit.op == ADD:
            if edit.kind > 0 and edit.kind in taken:
                return f"hot cue slot {edit.kind} is already used in Rekordbox"

            if edit.kind > 0:
                taken.add(edit.kind)

            continue

        matches = [c for c in mine if c.kind == edit.kind and c.position_ms == edit.old_ms]

        if len(matches) != 1:
            return f"the cue at {edit.old_ms} ms (kind {edit.kind}) isn't there exactly once"

        if matches[0].out_ms not in (None, -1, 0):
            return "that cue is a loop, which this doesn't change"

        if (edit.kind, edit.old_ms) in touched:
            return "the same cue is edited twice"

        touched.add((edit.kind, edit.old_ms))

    return None


def _plan_key(plan: EditPlan) -> list[tuple]:
    return [(t.content_id, t.adds, t.moves, t.removes) for t in plan.tracks]


def _cue_key(cues) -> list[tuple[str, int, int]]:
    return sorted((c.content_id, c.kind, c.position_ms) for c in cues)


def _expected(before: DbSnapshot, plan: EditPlan) -> list[DbCue]:
    gone = {cue_id for t in plan.tracks for cue_id, *_ in t.removes}
    moved = {cue_id: ms for t in plan.tracks for cue_id, _, _, ms in t.moves}
    kept = [
        DbCue(c.content_id, c.kind, moved.get(c.id, c.position_ms)) for c in before.cues if c.id not in gone
    ]
    return kept + [DbCue(t.content_id, kind, ms) for t in plan.tracks for kind, ms in t.adds]


def apply_edit_plan(plan: EditPlan, db_path: Path, backend: Backend, replan) -> ApplyResult:
    """Make the planned changes, verified, journaled, undoable.

    `replan` takes a fresh snapshot and returns the plan it would make now: if that differs from `plan`, the
    database changed since the dry run and nothing is written.
    """
    _require_rekordbox_closed()

    if not plan.tracks:
        raise DatabaseError("There are no cue changes to make.")

    before = read_snapshot(db_path, backend)

    if _plan_key(replan(before)) != _plan_key(plan):
        raise DatabaseError("Rekordbox's database changed since this was planned. Nothing was written. Run a dry run again.")

    expected = _expected(before, plan)
    backup = _backup_database(db_path, backend, before)
    journal_path = _journal_path(cuebridge_home() / "undo", EDIT_JOURNALS)
    journal = {
        "version": JOURNAL_VERSION, "kind": "cue-edits", "createdAt": datetime.now().isoformat(timespec="seconds"),
        "database": str(db_path), "backup": str(backup), "state": "pending",
        "tracks": [
            {
                "contentId": t.content_id, "title": t.title, "adds": [list(a) for a in t.adds],
                "moves": [list(m) for m in t.moves], "removes": [list(r) for r in t.removes],
                "after": [[k, ms] for c, k, ms in _cue_key(e for e in expected if e.content_id == t.content_id)],
                "token": None,
            }
            for t in plan.tracks
        ],
    }
    _save_journal(journal_path, journal)

    writer = backend.open_for_write(db_path)

    try:
        for entry in journal["tracks"]:
            entry["token"] = writer.edit_cues(
                entry["contentId"],
                [tuple(a) for a in entry["adds"]],
                [(m[0], m[3]) for m in entry["moves"]],
                [r[0] for r in entry["removes"]],
            )

        journal["state"] = "writing"
        _save_journal(journal_path, journal)
        writer.commit()
    except Exception as error:
        try:
            writer.rollback()
        except Exception:
            pass
        writer.close()
        _restore(backup, db_path)
        journal["state"] = "failed"
        _save_journal(journal_path, journal)
        raise DatabaseError(f"Writing to the database failed and the backup was put back: {error}") from None

    writer.close()
    journal["state"] = "written"
    _save_journal(journal_path, journal)

    try:
        after = read_snapshot(db_path, backend)
        problems = []

        if after.contents != before.contents:
            problems.append("the track list changed")

        if _cue_key(after.cues) != _cue_key(expected):
            problems.append("the cues aren't exactly as planned")

        if after.playlists != before.playlists:
            problems.append("the playlists changed")
    except Exception as error:
        problems = [f"the database couldn't be read back ({error})"]

    if problems:
        _restore(backup, db_path)
        journal["state"] = "reverted"
        _save_journal(journal_path, journal)
        raise DatabaseError("Verification failed (" + "; ".join(problems) + ") and the backup was put back.")

    journal["state"] = "verified"
    _save_journal(journal_path, journal)

    return ApplyResult(journal_path, backup, plan.cue_count)


def undo_cue_edits(journal_path: Path, backend: Backend, dry_run: bool = False) -> UndoResult:
    """Put each changed track's cues back as they were, if they are still as this run left them."""
    try:
        journal = json.loads(Path(journal_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise DatabaseError(f"Could not read the journal {journal_path}.") from None

    if journal.get("kind") != "cue-edits":
        raise DatabaseError(f"{journal_path} is not a cue edit journal.")

    if not dry_run:
        _require_rekordbox_closed()

    db_path = Path(journal["database"])
    snapshot = read_snapshot(db_path, backend)
    present = {c.id for c in snapshot.contents}
    result = UndoResult()
    restore = []

    for entry in journal["tracks"]:
        label = f"cues on {entry['title'] or entry['contentId']}"
        now = [[k, ms] for _, k, ms in _cue_key(c for c in snapshot.cues if c.content_id == entry["contentId"])]

        if entry["contentId"] not in present or not entry.get("token"):
            result.skipped.append((label, "the track is gone or nothing was written"))
        elif now != entry["after"]:
            result.skipped.append((label, "the cues have changed since, so they were left alone"))
        else:
            restore.append(entry)
            result.removed.append(label)

    if dry_run or not restore:
        return result

    writer = backend.open_for_write(db_path)

    try:
        for entry in reversed(restore):
            writer.restore_cues(entry["contentId"], entry["token"])

        writer.commit()
    except Exception as error:
        writer.rollback()
        writer.close()
        raise DatabaseError(f"Undoing failed: {error}") from None

    writer.close()
    journal["state"] = "undone"
    _save_journal(Path(journal_path), journal)

    return result
