"""Two-way cue sync: remember what already agrees, then carry changes between Rekordbox and Serato."""

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from cuebridge.services.compare import two_way_report
from cuebridge.services.cues import linked_journal, sync_record, two_way, two_way_run
from cuebridge.services.cues.sync_record import TrackRecord
from cuebridge.services.rekordbox import cue_edits
from cuebridge.services.rekordbox import db as rekordbox_db
from cuebridge.services.reports import library_reports
from cuebridge.services.reports.library_queries import format_time
from cuebridge.services.serato import sync as serato_sync
from cuebridge.tools.common import apple_library, db_target, mcp, translate_errors
from cuebridge.tools.cue_source import read_cue_source
from cuebridge.tools.serato import _two_way_report


def _record_of(standing) -> TrackRecord:
    """What to remember for a track that is in sync. With no plan (no Serato tag and no cues anywhere): nothing shared."""
    return standing.plan.record if standing.plan else TrackRecord()


WRITER = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)


@mcp.tool(annotations=WRITER)
@translate_errors
def remember_agreed_cues(
    dry_run: bool = True,
    expected_tracks: int | None = None,
    track_ids: list[str] | None = None,
    use_apple_music_paths: bool = True,
    database_path: str | None = None,
) -> dict:
    """Remember the tracks whose cues already agree in Rekordbox and Serato, so later edits can be carried across.

    The two-way sync needs to know what both programs agreed on last time:
    without it, an edit on one side looks like a difference to choose about.
    This writes ONLY CueBridge's own sync record (~/.cuebridge/sync-record.json),
    for tracks that report_two_way_sync says agree (or have no cues in either
    program) and have no record yet. No cue, audio file or Rekordbox data
    changes, so neither app has to be closed.

    - Call it with dry_run=true first (the default) and tell the user how many
      tracks, then with their go-ahead dry_run=false and expected_tracks set to
      the dry run's "tracksToRemember".
    - A journal is written first and the record is read back;
      undo_keep_serato_only_cues reverses it.

    `track_ids` limits it to those tracks; an empty list means none.
    """
    _, records, report = _two_way_report(use_apple_music_paths, True, database_path)
    wanted = None if track_ids is None else set(track_ids)
    items = [
        i for i in report.items
        if i.status in (two_way_report.AGREE, two_way_report.NO_CUES) and i.track_id not in records
        and (wanted is None or i.track_id in wanted)
    ]
    shared = sum(1 for i in items if _record_of(i).pairs)
    result = {
        "dryRun": dry_run,
        "tracksToRemember": len(items),
        "withSharedCues": shared,
        "withNoCues": len(items) - shared,
        "notEligible": sorted(wanted - {i.track_id for i in items}) if wanted is not None else [],
    }

    if not items:
        result["summary"] = "No track needs remembering. Nothing was saved."
        return result

    if dry_run:
        result["summary"] = (
            f"Would remember {len(items)} track(s) as in sync ({shared} with shared cues, {len(items) - shared} with "
            "no cues in either program). Only CueBridge's sync record would be written. Nothing has been saved."
        )
        return result

    if expected_tracks != len(items):
        raise ToolError(
            f"This would remember {len(items)} track(s), but expected_tracks was {expected_tracks!r}. "
            "Run a dry run, show the user the number, and pass it as expected_tracks."
        )

    journal = sync_record.apply_changes({i.track_id: _record_of(i) for i in items})
    result["journal"] = str(journal)
    result["summary"] = (
        f"Saved and read back: {len(items)} track(s) remembered as in sync. No cue was changed. To reverse this, "
        f"call undo_keep_serato_only_cues (journal: {journal})."
    )
    return result


def _describe(change: two_way.Change) -> str:
    where = f"slot {change.slot + 1}"

    if change.kind == two_way.ADD:
        return f"{change.origin} cue added in {where} at {format_time(change.ms)}"

    if change.kind == two_way.MOVE:
        return f"{where} moved from {format_time(change.old_ms)} to {format_time(change.ms)}"

    if change.kind == two_way.RELOCATE:
        return f"memory cue moved from slot {change.old_slot + 1} to {where}"

    return f"{where} cue at {format_time(change.old_ms)} deleted"


@mcp.tool(annotations=WRITER)
@translate_errors
def sync_cues_both_ways(
    dry_run: bool = True,
    expected_tracks: int | None = None,
    expected_cue_changes: int | None = None,
    track_ids: list[str] | None = None,
    use_apple_music_paths: bool = True,
    database_path: str | None = None,
) -> dict:
    """Carry cue changes between Rekordbox and Serato, both ways, for tracks that need no choice.

    Compares each track with what both programs agreed on last time (the sync
    record; see remember_agreed_cues). A cue added, moved or deleted in only one
    program is added, moved or deleted in the other. A track where both changed
    differently, or with no record to explain a difference, is never touched
    here: report_two_way_sync lists those for the user to decide.

    Deletions carry over, so a cue deleted in one program is deleted in the
    other. Always tell the user the deletion counts. A track that either
    program couldn't take is left out whole (see leftOut), so no track is
    half-changed. Only hot cues are written into Rekordbox (not loops, colors or
    names); a cue whose Serato time had to be converted with an unverified
    correction is listed under checkByHand.

    One approval covers both programs:
    - Call it with dry_run=true first (the default). Show the user the counts
      for each program, the deletions, checkByHand, leftOut and the examples.
    - With their go-ahead, call it with dry_run=false and expected_tracks and
      expected_cue_changes set to the dry run's numbers. If they no longer
      match, nothing is written. Rekordbox AND Serato DJ Pro must be closed.
    - Rekordbox is written first (one backup, one journal), then the audio
      files. A track's sync record is saved only after both programs were read
      back and agree; any track that doesn't stays reported and is finished by
      the next run.
    - One journal covers it all: undo_two_way_changes reverses Rekordbox, the
      files and the record together, and also puts back the program the user
      edited, so after an undo both programs hold what they did before the edit.

    `track_ids` only narrows the run (an empty list means none).
    """
    library, records, report = _two_way_report(use_apple_music_paths, True, database_path)
    db_path = db_target(database_path)
    backend = rekordbox_db.default_backend()
    snapshot = rekordbox_db.read_snapshot(db_path, backend)
    music = apple_library() if use_apple_music_paths else None
    moved = (
        library_reports.moved_file_paths(library_reports.find_missing_rekordbox_files(library.tracks, music))
        if music
        else None
    )
    run = two_way_run.build_run(library.tracks, report.items, snapshot, moved, track_ids)
    counts = run.counts
    total = run.total_changes
    deletions = {side: counts[side]["remove"] for side in counts}
    result = {
        "dryRun": dry_run,
        "tracksToSync": len(run.included),
        "cueChanges": total,
        "rekordbox": dict(counts[two_way.REKORDBOX]),
        "serato": dict(counts[two_way.SERATO]),
        "cuesDeletedInRekordbox": deletions[two_way.REKORDBOX],
        "cuesDeletedInSerato": deletions[two_way.SERATO],
        "checkByHand": [{"title": s.title, "artist": s.artist} for s in run.check_by_hand],
        "leftOut": [{"trackId": i, "title": title, "why": why} for i, title, why in run.left_out],
        "needChoice": report.counts[two_way_report.NEEDS_CHOICE],
        "seratoIsRunning": serato_sync.is_serato_running(),
        "rekordboxIsRunning": rekordbox_db.rekordbox_running(),
        "examples": [
            {"trackId": s.track_id, "title": s.title, "artist": s.artist, "changes": [
                f"{c.side}: {_describe(c)}" for c in s.plan.changes
            ]}
            for s in run.included[:10]
        ],
    }

    if not run.included:
        result["summary"] = "Nothing can be synced without a choice, and nothing was written."
        return result

    deleted = (
        f" This deletes {deletions[two_way.REKORDBOX]} cue(s) in Rekordbox and {deletions[two_way.SERATO]} in Serato."
        if any(deletions.values()) else ""
    )

    if dry_run:
        running = [
            name for name, up in (("Rekordbox", result["rekordboxIsRunning"]), ("Serato DJ Pro", result["seratoIsRunning"]))
            if up
        ]
        result["summary"] = (
            f"Would make {total} cue change(s) on {len(run.included)} track(s): Rekordbox {dict(counts[two_way.REKORDBOX])}, "
            f"Serato {dict(counts[two_way.SERATO])}.{deleted} {len(run.left_out)} track(s) are left out. "
            "Nothing has been written."
            + (f" Quit {' and '.join(running)} before applying." if running else "")
        )
        return result

    if (expected_tracks, expected_cue_changes) != (len(run.included), total):
        raise ToolError(
            f"This would change {total} cue(s) on {len(run.included)} track(s), but expected_tracks was "
            f"{expected_tracks!r} and expected_cue_changes {expected_cue_changes!r}. "
            "Run a dry run, show the user, and pass its numbers."
        )

    if result["seratoIsRunning"] or result["rekordboxIsRunning"]:
        raise ToolError("Rekordbox and Serato DJ Pro must both be closed. Nothing was written.")

    rekordbox_result = None

    if run.rekordbox_edits:
        edits = run.rekordbox_edits
        plan = two_way_run.plan_each(snapshot, edits)
        rekordbox_result = cue_edits.apply_edit_plan(
            plan, db_path, backend, lambda fresh: two_way_run.plan_each(fresh, edits)
        )

    audio = serato_sync.apply_sync_plan(run.serato) if run.serato.to_change else None
    failed = {i.track_id for i, _ in audio.failed} if audio else set()

    # Both programs are read again, and a track is remembered only if they now agree.
    fresh = read_cue_source("database", database_path)
    after = two_way_report.build_report(
        [t for t in fresh.tracks if t.trackId in {s.track_id for s in run.included}], records, moved, fresh.incomplete
    )
    settled = {
        i.track_id: _record_of(i) for i in after.items
        if i.track_id not in failed
        and i.status in (two_way_report.AGREE, two_way_report.NO_CUES, two_way_report.SERATO_ONLY_KEPT)
    }
    record_journal = sync_record.apply_changes(settled) if settled else None
    linked = linked_journal.save(
        audio.journal if audio else None, record_journal, rekordbox_result.journal if rekordbox_result else None,
        both_ways=True,
    )
    not_remembered = [s.title or s.track_id for s in run.included if s.track_id not in settled]
    result.update({
        "journal": str(linked),
        "rekordboxJournal": str(rekordbox_result.journal) if rekordbox_result else None,
        "audioJournal": str(audio.journal) if audio and audio.journal else None,
        "recordJournal": str(record_journal) if record_journal else None,
        "filesWritten": len(audio.verified) if audio else 0,
        "filesThatFailedAndWereRestored": [
            {"title": i.title, "file": str(i.path), "problem": why} for i, why in (audio.failed if audio else [])
        ],
        "tracksRemembered": len(settled),
        "notRemembered": not_remembered,
    })
    result["summary"] = (
        f"Done: {total} cue change(s) planned on {len(run.included)} track(s); Rekordbox "
        f"{'was written and read back' if rekordbox_result else 'needed no change'}, "
        f"{len(audio.verified) if audio else 0} audio file(s) were written and verified, and {len(settled)} track(s) "
        "are remembered as in sync."
        + (f" {len(not_remembered)} track(s) don't agree yet and stay reported; the next run finishes them: "
           + ", ".join(not_remembered[:5]) + "." if not_remembered else "")
        + f" To reverse all of it: undo_two_way_changes (journal: {linked})."
    )
    return result
