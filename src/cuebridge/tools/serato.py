"""Serato: comparing Rekordbox's cues with Serato's, writing them into the audio files, and undo."""

import json
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from cuebridge.services.compare import cue_compare, two_way_report
from cuebridge.services.cues import linked_journal, settle, sync_record, two_way_run, two_way_undo
from cuebridge.services.rekordbox import cue_edits
from cuebridge.services.rekordbox import db as rekordbox_db
from cuebridge.services.reports import library_reports
from cuebridge.services.reports.library_queries import format_time
from cuebridge.services.serato import sync as serato_sync
from cuebridge.tools.common import (
    READ_ONLY,
    apple_library,
    db_target,
    mcp,
    translate_errors,
)
from cuebridge.tools.cue_source import read_cue_source

COMPARE_SHOW = ("differences", "differs", "rekordbox_only", "serato_only", "skipped", "match", "all")


# Nothing to act on in these, so they get a short row: a long list of full rows is mostly paid for again and again.
BRIEF_STATUSES = (cue_compare.MATCH, cue_compare.NO_CUES)


def _compared_row(item) -> dict:
    row = {"trackId": item.track_id, "title": item.title, "artist": item.artist, "status": item.status}

    if item.status in BRIEF_STATUSES:
        if item.reason:
            row["note"] = item.reason

        if item.rekordbox_cues:
            row["cues"] = item.rekordbox_cues

        return row

    return {
        **row,
        "file": str(item.path) if item.path else None,
        "note": item.reason,
        "rekordboxCues": item.rekordbox_cues,
        "seratoCues": item.serato_cues,
        "differences": [
            {"slot": d.slot, "kind": d.kind, "rekordbox": d.rekordbox, "serato": d.serato, "deltaMs": d.delta_ms}
            for d in item.differences
        ],
    }


@mcp.tool(annotations=READ_ONLY)
@translate_errors
def compare_cues(
    show: str = "differences",
    limit: int = 25,
    offset: int = 0,
    cue_source: str = "auto",
    include_memory_cues: bool = True,
    use_apple_music_paths: bool = True,
    playlisted_only: bool = True,
    database_path: str | None = None,
) -> dict:
    """Compare Rekordbox's cues with the cues in Serato's tags. Read-only: nothing is changed.

    Reports, per track: cues Rekordbox has and Serato lacks, Serato cues Rekordbox
    lacks (a sync_cues_to_serato run would remove those, so look here before syncing),
    and cues in both that differ in position (with how many ms), colour or name.
    "What Serato should hold" follows the sync's own rules (hot cues in their slots,
    memory cues in the free slots when include_memory_cues is true, the timing
    correction for the file type), so a track that matches is one the sync would
    leave alone. MP3 and WAV only; loops aren't compared yet (they are counted).

    `show` picks which tracks to list: "differences" (the default: any track that
    differs, has cues only in Rekordbox, or only in Serato), or one of "differs",
    "rekordbox_only", "serato_only", "skipped" (files that couldn't be read, with
    why), "match", or "all". The counts always cover every track compared. Results
    are paged with `limit` and `offset`. A track that matches, or has no cues in
    either, gets a short row (get_track_cues with its trackId gives its file and
    cues). When the summary says only part of the list is here, tell the user how
    many you listed out of how many.

    Rekordbox's cues come from its live database when it can be read (see
    `cue_source`, as in sync_cues_to_serato). Tracks with cues in Rekordbox are
    always compared; tracks without any are compared too if they are in a playlist
    (that is how Serato-only cues are found), or every track with
    `playlisted_only=false` (thousands of files, so slower). With an XML export
    there is no playlist information, so only tracks with Rekordbox cues are read.
    Reading the files' tags takes a moment for a big library.
    """
    if show not in COMPARE_SHOW:
        raise ToolError(f"show must be one of: {', '.join(COMPARE_SHOW)}.")

    library = read_cue_source(cue_source, database_path)
    music = apple_library() if use_apple_music_paths else None
    moved = (
        library_reports.moved_file_paths(library_reports.find_missing_rekordbox_files(library.tracks, music))
        if music
        else None
    )
    scope_note = None

    if playlisted_only and library.playlisted is not None:
        tracks = [t for t in library.tracks if t.cues or t.trackId in library.playlisted]
    elif playlisted_only:
        tracks = [t for t in library.tracks if t.cues]
        scope_note = "Read from an XML export, which has no playlist information: only tracks with Rekordbox cues were compared."
    else:
        tracks = list(library.tracks)

    comparison = cue_compare.compare_cues(tracks, moved, include_memory_cues)
    wanted = {
        "differences": (cue_compare.DIFFERS, cue_compare.REKORDBOX_ONLY, cue_compare.SERATO_ONLY),
        "all": tuple(i.status for i in comparison.items),
    }.get(show, (show,))
    order = {cue_compare.DIFFERS: 0, cue_compare.REKORDBOX_ONLY: 1, cue_compare.SERATO_ONLY: 2}
    matching = sorted(
        comparison.with_status(*wanted), key=lambda i: (order.get(i.status, 3), (i.title or "").casefold(), i.track_id)
    )
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    page = matching[offset : offset + limit]
    counts = comparison.counts

    return {
        "cuesFrom": library.label,
        "cueNotes": library.notes + ([scope_note] if scope_note else []),
        "tracksCompared": len(comparison.items),
        "match": counts[cue_compare.MATCH],
        "differ": counts[cue_compare.DIFFERS],
        "cuesOnlyInRekordbox": counts[cue_compare.REKORDBOX_ONLY],
        "cuesOnlyInSerato": counts[cue_compare.SERATO_ONLY],
        "noCuesAnywhere": counts[cue_compare.NO_CUES],
        "skipped": counts[cue_compare.SKIPPED],
        "skippedBecause": dict(comparison.skip_reasons),
        "differencesByKind": dict(comparison.difference_kinds),
        "loopsNotCompared": comparison.loops_not_compared,
        "shown": show,
        "total": len(matching),
        "returned": len(page),
        "hasMore": offset + len(page) < len(matching),
        "tracks": [_compared_row(i) for i in page],
        "summary": (
            f"Compared {len(comparison.items)} tracks: {counts[cue_compare.MATCH]} match, {counts[cue_compare.DIFFERS]} differ, "
            f"{counts[cue_compare.REKORDBOX_ONLY]} have cues only in Rekordbox, {counts[cue_compare.SERATO_ONLY]} only in Serato, "
            f"{counts[cue_compare.SKIPPED]} skipped. Nothing was changed."
            + (
                f" This result lists only {len(page)} of the {len(matching)} tracks asked for (from offset {offset}); "
                "the counts cover all of them."
                if len(page) < len(matching) else ""
            )
            + (
                f" sync_cues_to_serato would rewrite Serato's cues on {counts[cue_compare.DIFFERS] + counts[cue_compare.REKORDBOX_ONLY]} of "
                "these tracks (Rekordbox wins, so Serato-only cues on them are removed)."
                if counts[cue_compare.DIFFERS] + counts[cue_compare.REKORDBOX_ONLY] else ""
            )
            + (
                f" The {counts[cue_compare.SERATO_ONLY]} Serato-only tracks have no Rekordbox cues, so the sync leaves them alone."
                if counts[cue_compare.SERATO_ONLY] else ""
            )
        ),
    }


TWO_WAY_SHOW = ("needs_choice", "changes", "no_serato_tag", "unreadable", "agree", "no_cues", "serato_only_kept", "all")


def _two_way_report(use_apple_music_paths: bool, playlisted_only: bool, database_path: str | None):
    """The live database's cues, the saved sync records, and where each track stands."""
    library = read_cue_source("database", database_path)
    music = apple_library() if use_apple_music_paths else None
    moved = (
        library_reports.moved_file_paths(library_reports.find_missing_rekordbox_files(library.tracks, music))
        if music
        else None
    )
    tracks = (
        [t for t in library.tracks if t.cues or t.trackId in library.playlisted or t.trackId in library.incomplete]
        if playlisted_only
        else list(library.tracks)
    )
    records = sync_record.load_records()

    return library, records, two_way_report.build_report(tracks, records, moved, library.incomplete)


def _standing_row(item) -> dict:
    row = {"trackId": item.track_id, "title": item.title, "artist": item.artist, "status": item.status}

    if item.status in (two_way_report.AGREE, two_way_report.NO_CUES):
        return row

    if item.reason:
        row["why"] = item.reason

    if item.pattern:
        row["pattern"] = item.pattern
        row["canKeepInSerato"] = item.keepable is not None

    if item.plan:
        row["timing"] = item.timing

        # Slots are numbered 1-8 here, as on the pads.
        if item.plan.choices:
            row["choices"] = [
                {
                    "reason": c.reason, "side": c.side, "slot": None if c.slot is None else c.slot + 1,
                    "rekordboxMs": c.rekordbox_ms, "seratoMs": c.serato_ms,
                }
                for c in item.plan.choices
            ]
        else:
            row["changes"] = [
                {"writesTo": c.side, "kind": c.kind, "slot": c.slot + 1, "ms": c.ms, "checkByHand": c.check_by_hand}
                for c in item.plan.changes
            ]

    if item.slot_gaps:
        row["seratoMinusExpectedMs"] = {slot + 1: gap for slot, gap in item.slot_gaps}

    return row


@mcp.tool(annotations=READ_ONLY)
@translate_errors
def report_two_way_sync(
    show: str = "needs_choice",
    limit: int = 25,
    offset: int = 0,
    use_apple_music_paths: bool = True,
    playlisted_only: bool = True,
    database_path: str | None = None,
) -> dict:
    """Show where a two-way cue sync would stand for each track. Read-only: nothing is changed or remembered.

    Two-way cue syncing isn't built yet: no tool can copy any cue reported here,
    so don't offer to. Use compare_cues and sync_cues_to_serato for today's
    one-way sync. The only choice that can be saved is leaving cues only in
    Serato (keep_serato_only_cues, for rows with canKeepInSerato). A track with
    no sync record is judged as a first sync: cues that already agree are
    accepted, and any other difference is a choice. Only hot and memory cue slots and times
    are looked at, not colors, names, loops in Serato or beatgrids. "Agree" means
    within the timing tolerance, not that a position was checked in the apps.

    Each track is one of: "agree", "no_cues", "serato_only_kept" (the user chose
    to keep its extra cues only in Serato, and nothing has changed since), "changes" (could be synced without
    asking; needs a record), "needs_choice", "no_serato_tag" (cues in Rekordbox,
    no Serato cue tag in the file) or "unreadable" (with why; never treated as
    having no cues). `patterns` sorts the tracks that need a choice by what is
    unexplained. In "same_slot_different_time", seratoMinusExpectedMs says how
    far apart the two cues in a slot are.

    `show` picks which tracks to list: one of those statuses, or "all". The counts
    always cover every track looked at. Results are paged with `limit` and
    `offset`; when the summary says only part of the list is here, tell the user
    how many you listed out of how many.

    Needs Rekordbox's live database (an XML export isn't used). By default it
    looks at tracks that are in a playlist or have Rekordbox cues. Reading the
    files' tags takes a moment for a big library.
    """
    if show not in TWO_WAY_SHOW:
        raise ToolError(f"show must be one of: {', '.join(TWO_WAY_SHOW)}.")

    library, records, report = _two_way_report(use_apple_music_paths, playlisted_only, database_path)
    matching = sorted(
        (i for i in report.items if show in ("all", i.status)),
        key=lambda i: (i.pattern or "", (i.title or "").casefold(), i.track_id),
    )
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    page = matching[offset : offset + limit]
    counts = report.counts

    return {
        "cuesFrom": library.label,
        "cueNotes": library.notes,
        "tracksLookedAt": len(report.items),
        "tracksWithASyncRecord": sum(1 for i in report.items if i.track_id in records),
        "agree": counts[two_way_report.AGREE],
        "noCues": counts[two_way_report.NO_CUES],
        "seratoOnlyKept": counts[two_way_report.SERATO_ONLY_KEPT],
        "canKeepInSerato": sum(1 for i in report.items if i.keepable is not None),
        "changes": counts[two_way_report.CHANGES],
        "needsChoice": counts[two_way_report.NEEDS_CHOICE],
        "noSeratoTag": counts[two_way_report.NO_SERATO_TAG],
        "unreadable": counts[two_way_report.UNREADABLE],
        "patterns": dict(report.patterns),
        "unreadableBecause": dict(report.unreadable_reasons),
        "shown": show,
        "total": len(matching),
        "returned": len(page),
        "hasMore": offset + len(page) < len(matching),
        "tracks": [_standing_row(i) for i in page],
        "summary": (
            f"Looked at {len(report.items)} tracks: {counts[two_way_report.AGREE]} agree, "
            f"{counts[two_way_report.NO_CUES]} have no cues, {counts[two_way_report.SERATO_ONLY_KEPT]} keep cues only in "
            f"Serato by choice, {counts[two_way_report.CHANGES]} have changes that need "
            f"no choice, {counts[two_way_report.NEEDS_CHOICE]} need a choice, "
            f"{counts[two_way_report.NO_SERATO_TAG]} have no Serato cue tag and "
            f"{counts[two_way_report.UNREADABLE]} are unreadable. Nothing was changed or remembered, and no tool can "
            "copy cues in a two-way sync yet."
            + (
                f" This result lists only {len(page)} of the {len(matching)} tracks asked for (from offset {offset}); "
                "the counts cover all of them."
                if len(page) < len(matching) else ""
            )
        ),
    }


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False
    )
)
@translate_errors
def keep_serato_only_cues(
    dry_run: bool = True,
    expected_tracks: int | None = None,
    expected_cues: int | None = None,
    track_ids: list[str] | None = None,
    use_apple_music_paths: bool = True,
    database_path: str | None = None,
) -> dict:
    """Remember that some cues should stay only in Serato, for a future two-way sync. No cue is changed.

    For tracks that report_two_way_sync marks canKeepInSerato: their extra cues
    are in Serato only. This writes ONLY CueBridge's own sync record
    (~/.cuebridge/sync-record.json): no audio file and nothing in Rekordbox, so
    neither app has to be closed. Cues are not copied, moved or deleted. The
    report then stops asking about them, until a kept cue changes or Rekordbox
    puts a different cue or a loop in its slot.

    sync_cues_to_serato reads this record and leaves those cues in place. A
    track where Rekordbox gets a cue in the same slot is skipped by it.

    - Call it with dry_run=true first (the default) and show the user the number
      of tracks and cues, with the track names.
    - Then, with their go-ahead, call it with dry_run=false and expected_tracks
      and expected_cues set to the dry run's counts.
    - A journal is written first and the record is read back;
      undo_keep_serato_only_cues reverses it.

    `track_ids` limits it to those tracks (IDs from report_two_way_sync); an
    empty list means none. Without it, every track that can be kept is included.
    """
    _, records, report = _two_way_report(use_apple_music_paths, True, database_path)
    wanted = None if track_ids is None else set(track_ids)
    items = sorted(
        (i for i in report.items if i.keepable is not None and (wanted is None or i.track_id in wanted)),
        key=lambda i: ((i.title or "").casefold(), i.track_id),
    )
    # Only the cues this answer is about: ones already kept, and unchanged, aren't counted again.
    newly = {
        i.track_id: sorted(
            set(i.keepable.serato_only) - set(records[i.track_id].serato_only if i.track_id in records else ()),
            key=lambda c: c.slot,
        )
        for i in items
    }
    cue_count = sum(len(cues) for cues in newly.values())
    result = {
        "dryRun": dry_run,
        "tracksToRemember": len(items),
        "cuesToKeepInSeratoOnly": cue_count,
        "notEligible": sorted(wanted - {i.track_id for i in items}) if wanted is not None else [],
        "tracks": [
            {
                "trackId": i.track_id, "title": i.title, "artist": i.artist,
                "cues": [f"slot {c.slot + 1}: {format_time(c.serato_ms)}" for c in newly[i.track_id]],
            }
            for i in items[:100]
        ],
    }
    listed = f" This result lists only 100 of the {len(items)} tracks." if len(items) > 100 else ""

    if not items:
        result["summary"] = "No track can be settled by keeping cues only in Serato. Nothing was saved."
        return result

    if dry_run:
        result["summary"] = (
            f"Would remember to keep {cue_count} cue(s) on {len(items)} track(s) only in Serato. Only CueBridge's sync "
            "record would be written; no cue changes. sync_cues_to_serato leaves these cues "
            f"in place. Nothing has been saved.{listed}"
        )
        return result

    if (expected_tracks, expected_cues) != (len(items), cue_count):
        raise ToolError(
            f"This would remember {cue_count} cue(s) on {len(items)} track(s), but expected_tracks was "
            f"{expected_tracks!r} and expected_cues {expected_cues!r}. Run a dry run, show the user, and pass its counts."
        )

    journal = sync_record.apply_changes({i.track_id: i.keepable for i in items})
    result["journal"] = str(journal)
    result["summary"] = (
        f"Saved and read back: {cue_count} cue(s) on {len(items)} track(s) will be kept only in Serato. No cue was "
        f"changed. To reverse this, call undo_keep_serato_only_cues (journal: {journal}).{listed}"
    )
    return result


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False
    )
)
@translate_errors
def settle_two_way_choices_with_rekordbox(
    track_ids: list[str],
    dry_run: bool = True,
    expected_files: int | None = None,
    use_apple_music_paths: bool = True,
    database_path: str | None = None,
) -> dict:
    """Answer "Rekordbox wins" for tracks that report_two_way_sync says need a choice.

    For each listed track, Serato's cues are made to match Rekordbox's: the
    audio file's Serato tag is rewritten (the same writer, safeguards and
    timing correction as sync_cues_to_serato), and any Serato cue Rekordbox
    lacks is removed, including one the user earlier chose to keep only in
    Serato. Nothing in Rekordbox is written. Afterwards the track's sync record
    is saved, but only if the file, read back, now agrees with Rekordbox; if
    not, the track stays reported and nothing is remembered.

    "Serato wins" is not available here: writing Serato's cues into a Rekordbox
    track that already has cues isn't built.

    `track_ids` is required, from report_two_way_sync; an empty list means no
    tracks, and a track that doesn't need a choice is left out (notEligible).

    - Call it with dry_run=true first (the default). Tell the user which Serato
      cues would be removed or moved, and any track with a timing correction
      that isn't verified (CHECK BY HAND).
    - With their go-ahead, call it with dry_run=false and expected_files set to
      the dry run's filesToChange. Serato DJ Pro must be closed.
    - It reports one "journal": undo_two_way_changes reverses the audio files
      and the sync record together. (The two parts' own journals, audioJournal
      and recordJournal, also work with undo_serato_sync and
      undo_keep_serato_only_cues.) Name undo_two_way_changes and the journal.
    """
    library, records, report = _two_way_report(use_apple_music_paths, True, database_path)
    wanted = set(track_ids)
    eligible = {i.track_id for i in report.items if i.status == two_way_report.NEEDS_CHOICE and i.track_id in wanted}
    tracks = [t for t in library.tracks if t.trackId in eligible]
    by_id = {t.trackId: t for t in tracks}
    music = apple_library() if use_apple_music_paths else None
    moved = (
        library_reports.moved_file_paths(library_reports.find_missing_rekordbox_files(library.tracks, music))
        if music
        else None
    )
    plan = serato_sync.build_sync_plan(tracks, moved_files=moved)  # nothing protected: Rekordbox wins here
    changes = plan.to_change
    running = serato_sync.is_serato_running()
    removed = sum(len(i.removed) for i in changes)
    moved_count = sum(len(i.moved) for i in changes)
    result = {
        "dryRun": dry_run,
        "cuesFrom": library.label,
        "filesToChange": len(changes),
        "notEligible": sorted(wanted - eligible),
        "existingSeratoCuesRemoved": removed,
        "existingSeratoCuesMoved": moved_count,
        "filesSkipped": [{"title": i.title, "why": i.reason} for i in plan.with_status("skip")]
        + [
            {"title": t.trackTitle, "why": "Rekordbox has no cues for it; this never removes all of a track's Serato cues"}
            for t in sorted((t for t in tracks if not t.cues), key=lambda t: t.trackId)
        ],
        "seratoIsRunning": running,
        "timingNotVerified": [{"title": i.title, "artist": i.artist, "note": i.timing.note} for i in plan.flagged_timing],
        "tracks": [
            {
                "trackId": i.track_id, "title": i.title, "artist": i.artist,
                "removed": serato_sync.describe_times(i.removed),
                "moved": [f"slot {s}: {format_time(old)} to {format_time(new)}" for s, old, new in i.moved],
                "seratoNow": serato_sync.describe_times(i.before),
                "afterSync": serato_sync.describe_times(i.after),
            }
            for i in changes[:25]
        ],
    }

    if not changes:
        result["summary"] = "No Serato file needs to change, and nothing was written or remembered."
        return result

    if dry_run:
        result["summary"] = (
            f"Would make Serato match Rekordbox on {len(changes)} track(s): removes {removed} Serato cue(s) and "
            f"moves {moved_count}. Nothing has been written."
            + (" Serato DJ Pro is running; quit it before applying." if running else "")
        )
        return result

    if expected_files != len(changes):
        raise ToolError(
            f"This would change {len(changes)} files, but expected_files was {expected_files!r}. "
            "Run a dry run, show the user the number, and pass it as expected_files."
        )

    outcome = serato_sync.apply_sync_plan(plan)
    settled = {}

    for item in outcome.verified:
        record = settle.record_after_write(by_id[item.track_id], item.path)

        if record is not None:
            settled[item.track_id] = record

    journal = sync_record.apply_changes(settled) if settled else None
    result["filesWritten"] = len(outcome.verified)
    result["filesThatFailedAndWereRestored"] = [
        {"title": i.title, "file": str(i.path), "problem": why} for i, why in outcome.failed
    ]
    result["tracksRemembered"] = len(settled)
    result["notRemembered"] = [i.title for i in outcome.verified if i.track_id not in settled]
    linked = linked_journal.save(outcome.journal, journal) if outcome.journal or journal else None
    result["journal"] = str(linked) if linked else None
    result["audioJournal"] = str(outcome.journal)
    result["recordJournal"] = str(journal) if journal else None
    result["summary"] = (
        f"Updated and verified {len(outcome.verified)} audio file(s)"
        + (f"; {len(outcome.failed)} failed and were left as they were" if outcome.failed else "")
        + f". Remembered {len(settled)} track(s) as in sync."
        + (f" {len(result['notRemembered'])} still don't agree after the write and stay reported." if result["notRemembered"] else "")
        + f" To reverse all of it: undo_two_way_changes (journal: {linked})."
    )
    return result


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False
    )
)
@translate_errors
def undo_two_way_changes(journal: str | None = None, dry_run: bool = True) -> dict:
    """Reverse a settle_two_way_choices_with_rekordbox or sync_cues_both_ways run: Rekordbox's cues, the audio files'
    cue tags and the sync record, together.

    `journal` is the path that run reported; by default the most recent one.
    The sync record is put back first, then the audio files, then Rekordbox, so
    a failure part-way leaves CueBridge remembering less, never more. For a
    sync_cues_both_ways run it also puts back the program the user edited (for
    example a cue deleted in Serato and carried to Rekordbox is restored in
    both), so the two programs agree again; a cue that changed since is left
    alone and reported under otherProgramLeftAlone. That put-back has its own
    journal (otherProgramJournal), which this same tool can reverse. A file
    whose tag was changed again since (for example by Serato) is left alone, and
    so is a track whose cues or record changed since. `dry_run` is true by
    default; ask the user before calling it with dry_run=false. Rekordbox and
    Serato DJ Pro must both be closed to apply.
    """
    path = Path(journal).expanduser() if journal else linked_journal.latest()

    if path is None:
        raise ToolError("There is no two-way journal to undo.")

    audio, record, rekordbox = linked_journal.read(path)
    both_ways = linked_journal.is_both_ways(path)

    if not dry_run and serato_sync.is_serato_running():
        raise ToolError("Serato DJ Pro is running. Quit it first; nothing was changed.")

    if not dry_run and (rekordbox or both_ways) and rekordbox_db.rekordbox_running():
        raise ToolError("Rekordbox is running. Quit it first; nothing was changed.")

    records = sync_record.undo_changes(record, dry_run=dry_run) if record else None
    # A run that carried an edit across: the program the user edited is put back too, not only the one it wrote.
    reverts, left_alone = (
        _plan_reverts(records, audio, rekordbox) if both_ways and records and records.changes and dry_run else ({}, [])
    )
    files = serato_sync.undo_sync(audio, dry_run=dry_run) if audio else None
    database = cue_edits.undo_cue_edits(rekordbox, rekordbox_db.default_backend(), dry_run=dry_run) if rekordbox else None
    reverted = None

    if both_ways and records and records.changes and not dry_run:
        reverts, left_alone = _plan_reverts(records, audio, rekordbox)
        reverted = _apply_reverts(reverts)

    verb = "Would restore" if dry_run else "Restored"
    other = {
        "alsoPutBackInRekordbox": sum(1 for r in reverts.values() if r.edits),
        "alsoPutBackInSerato": sum(1 for r in reverts.values() if r.serato is not None),
        "otherProgramLeftAlone": [{"track": t, "why": why} for t, why in left_alone],
        "otherProgramJournal": str(reverted) if reverted else None,
    }
    return {
        **other,
        "dryRun": dry_run,
        "journal": str(path),
        "tracksRecordRestored": len(records.restored) if records else 0,
        "tracksRecordLeftAlone": list(records.left_alone) if records else [],
        "filesRestored": len(files.restored) if files else 0,
        "filesAlreadyOriginal": len(files.already_original) if files else 0,
        "filesLeftAlone": [{"file": f, "why": why} for f, why in files.skipped] if files else [],
        "rekordboxTracksRestored": len(database.removed) if database else 0,
        "rekordboxTracksLeftAlone": [{"track": t, "why": why} for t, why in database.skipped] if database else [],
        "summary": (
            f"{verb} the sync record for {len(records.restored) if records else 0} track(s), the cues in "
            f"{len(files.restored) if files else 0} audio file(s) and Rekordbox's cues on "
            f"{len(database.removed) if database else 0} track(s); "
            f"{(len(records.left_alone) if records else 0) + (len(files.skipped) if files else 0) + (len(database.skipped) if database else 0)} "
            "were left alone."
            + (
                f" The program the edit was made in {'would also be' if dry_run else 'was also'} put back too: "
                f"{other['alsoPutBackInRekordbox']} track(s) in Rekordbox, {other['alsoPutBackInSerato']} in Serato"
                + (f"; {len(left_alone)} left alone because a cue changed since" if left_alone else "")
                + (f" (to reverse that: undo_two_way_changes, journal {reverted})" if reverted else "")
                + "."
                if both_ways and (reverts or left_alone) else ""
            )
        ),
    }


def _journal_entries(path: Path | None, key: str) -> list[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))[key] if path else []
    except (OSError, ValueError, KeyError):
        return []


def _plan_reverts(records, audio: Path | None, rekordbox: Path | None):
    """What to change in the program a run did NOT write, for each track whose record is being put back."""
    library = read_cue_source("database")
    written_rekordbox = {e["contentId"] for e in _journal_entries(rekordbox, "tracks")}
    written_files = {Path(e["path"]) for e in _journal_entries(audio, "entries")}
    tracks = {t.trackId: t for t in library.tracks}
    return two_way_undo.build_reverts(records.changes, tracks, written_rekordbox, written_files)


def _apply_reverts(reverts) -> Path | None:
    """Write those reverts (Rekordbox first, then Serato) and return a journal that undoes them, if any were written."""
    if not reverts:
        return None

    library = read_cue_source("database")
    tracks = {t.trackId: t for t in library.tracks}
    db_path, backend = db_target(None), rekordbox_db.default_backend()
    rekordbox_journal = audio_journal = None
    edits = [
        cue_edits.TrackEdits(i, tracks[i].trackTitle, tracks[i].artist, r.edits) for i, r in reverts.items() if r.edits
    ]

    if edits:
        plan = two_way_run.plan_each(rekordbox_db.read_snapshot(db_path, backend), edits)

        if plan.tracks:
            rekordbox_journal = cue_edits.apply_edit_plan(
                plan, db_path, backend, lambda fresh: two_way_run.plan_each(fresh, edits)
            ).journal

    wanted = {i: r.serato for i, r in reverts.items() if r.serato is not None}

    if wanted:
        plan = serato_sync.plan_exact_cues([tracks[i] for i in wanted], wanted)

        if plan.to_change:
            audio_journal = serato_sync.apply_sync_plan(plan).journal

    if rekordbox_journal or audio_journal:
        return linked_journal.save(audio_journal, None, rekordbox_journal)

    return None


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False
    )
)
@translate_errors
def undo_keep_serato_only_cues(journal: str | None = None, dry_run: bool = True) -> dict:
    """Reverse a keep_serato_only_cues run: put CueBridge's sync record back as it was. No cue is changed.

    `journal` is the path that run reported; by default the most recent one. A
    track whose record has changed since is left alone. `dry_run` is true by
    default; ask the user before calling it with dry_run=false.
    """
    path = Path(journal).expanduser() if journal else sync_record.latest_journal()

    if path is None:
        raise ToolError("There is no sync record journal to undo.")

    outcome = sync_record.undo_changes(path, dry_run=dry_run)

    return {
        "dryRun": dry_run,
        "journal": str(path),
        "tracksRestored" if not dry_run else "tracksThatWouldBeRestored": len(outcome.restored),
        "tracksAlreadyUndone": len(outcome.already_undone),
        "tracksLeftAlone": list(outcome.left_alone),
        "summary": (
            f"{'Would restore' if dry_run else 'Restored'} the sync record for {len(outcome.restored)} track(s); "
            f"{len(outcome.already_undone)} were already undone and {len(outcome.left_alone)} were left alone."
        ),
    }


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False
    )
)
@translate_errors
def sync_cues_to_serato(
    dry_run: bool = True,
    expected_files: int | None = None,
    track_ids: list[str] | None = None,
    include_memory_cues: bool = True,
    use_apple_music_paths: bool = True,
    cue_source: str = "auto",
) -> dict:
    """Copy Rekordbox's cues into the Serato tags of the audio files.

    The cues are read from Rekordbox's live database when it can be read (no XML
    export needed, and always current), otherwise from the loaded XML export.
    `cue_source` forces one: "database" or "xml" ("auto" is the default).

    Rekordbox wins: for every track that has cues in Rekordbox, the hot cues in
    the file's Serato tag are replaced by the Rekordbox hot cues (same slots),
    plus the memory cues in the free slots when include_memory_cues is true.
    The one exception: Serato cues the user chose to keep only in Serato
    (keep_serato_only_cues) stay where they are and no memory cue takes their
    slot. If Rekordbox itself has a cue in such a slot, that track is skipped
    (see skippedBecause) because the user has to choose.
    Positions get the timing correction for the file type. Tracks with no cues
    in Rekordbox are never touched. MP3 and WAV only.

    Loops: Rekordbox loops are not copied ("loopsIgnored" counts them), and a
    loop does not protect its slot. A Serato cue in a slot where Rekordbox has a
    hot loop is therefore removed, and counted in the removed numbers, unless it
    is one the user chose to keep. Loops that exist only in Serato are left alone.

    This edits the user's audio files, so be careful:
    - Call it with dry_run=true first (the default). It changes nothing and
      reports how many files would change, which are skipped and why, and which
      files had a timing correction it could not verify.
    - It also counts the existing Serato cues that would be removed or moved to
      another time. Always tell the user those numbers.
    - Show the user that summary and get their go-ahead. Then call again with
      dry_run=false and expected_files set to the "filesToChange" number from
      the dry run. If the number no longer matches, nothing is written.
    - Serato DJ Pro must be closed, otherwise it can overwrite the change. The
      dry run reports whether it is running.
    - Only the 470-byte cue tag is overwritten. The original bytes are saved to
      a journal first, each file is read back to check nothing else changed, a
      file that fails the check is restored at once, and undo_serato_sync
      reverses a whole run.

    `track_ids` limits the sync to some tracks (IDs from search_tracks).
    `use_apple_music_paths`: when an Apple Music library is loaded, a track
    whose file is missing at the Rekordbox path is synced at the path Apple
    Music has for it (see find_missing_files).
    """
    library = read_cue_source(cue_source)
    music = apple_library() if use_apple_music_paths else None
    moved = (
        library_reports.moved_file_paths(library_reports.find_missing_rekordbox_files(library.tracks, music))
        if music
        else None
    )
    # A damaged record raises: doubt about which cues are kept counts as "some are".
    plan = serato_sync.build_sync_plan(
        library.tracks,
        track_ids=track_ids,
        include_memory_cues=include_memory_cues,
        moved_files=moved,
        protected=sync_record.kept_slots(sync_record.load_records()),
    )

    changes = plan.to_change
    running = serato_sync.is_serato_running()
    losing = [i for i in changes if i.removed or i.moved]
    removed = sum(len(i.removed) for i in changes)
    moved_count = sum(len(i.moved) for i in changes)

    result = {
        "dryRun": dry_run,
        "cuesFrom": library.label,
        "cueNotes": library.notes,
        "filesToChange": len(changes),
        "existingSeratoCuesRemoved": removed,
        "existingSeratoCuesMoved": moved_count,
        "filesWhereExistingCuesAreRemovedOrMoved": len(losing),
        "removedOrMovedExamples": [
            {
                "title": i.title,
                "artist": i.artist,
                "removed": serato_sync.describe_times(i.removed),
                "moved": [
                    f"slot {slot}: {format_time(old)} to {format_time(new)}" for slot, old, new in i.moved
                ],
            }
            for i in sorted(losing, key=lambda i: -len(i.removed))[:10]
        ],
        "keptSeratoCuesLeftInPlace": sum(i.kept for i in plan.items if i.status != "skip"),
        "filesAlreadyUpToDate": len(plan.with_status("unchanged")),
        "filesSkipped": len(plan.with_status("skip")),
        "skippedBecause": dict(plan.skip_reasons),
        "seratoIsRunning": running,
        "loopsIgnored": plan.loops_ignored,
        "foundViaAppleMusic": sum(1 for i in plan.items if i.relocated_from and i.status != "skip"),
        "tracksNotPlannedBecauseOfTheFileLimit": plan.not_planned,
        "timingNotVerified": [
            {"title": i.title, "artist": i.artist, "note": i.timing.note} for i in plan.flagged_timing[:10]
        ],
        "examples": [
            {
                "title": i.title,
                "artist": i.artist,
                "file": str(i.path),
                "seratoNow": serato_sync.describe_times(i.before),
                "afterSync": serato_sync.describe_times(i.after),
            }
            for i in changes[:5]
        ],
    }

    if not changes:
        result["summary"] = "No Serato file needs to change, and nothing was written."
        return result

    warning = " Serato DJ Pro is running; quit it before applying." if running else ""
    loss = (
        f"Warning: this removes {removed} existing Serato cue(s) and moves {moved_count}, on {len(losing)} file(s). "
        if losing
        else ""
    )

    if dry_run:
        result["summary"] = (
            f"{loss}Would update the cues in {len(changes)} audio files (Rekordbox wins). "
            f"{len(plan.with_status('unchanged'))} already match and {len(plan.with_status('skip'))} are skipped. "
            f"Nothing has been written.{warning}"
        )
        return result

    if expected_files != len(changes):
        raise ToolError(
            f"This would change {len(changes)} files, but expected_files was {expected_files!r}. "
            "Run a dry run, show the user the number, and pass it as expected_files."
        )

    outcome = serato_sync.apply_sync_plan(plan)

    result["filesWritten"] = len(outcome.verified)
    result["filesThatFailedAndWereRestored"] = [
        {"title": i.title, "file": str(i.path), "problem": why} for i, why in outcome.failed
    ]
    result["journal"] = str(outcome.journal)
    result["summary"] = (
        f"Updated and verified the cues in {len(outcome.verified)} audio files"
        + (f"; {len(outcome.failed)} failed and were left as they were" if outcome.failed else "")
        + f". To reverse this, call undo_serato_sync (journal: {outcome.journal})."
    )
    return result


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False
    )
)
@translate_errors
def undo_serato_sync(journal: str | None = None, dry_run: bool = True) -> dict:
    """Reverse a sync_cues_to_serato run by putting back the original cue bytes.

    `journal` is the journal path the sync reported; by default the most recent
    one. A file whose cue tag was changed again afterwards (for example by Serato)
    is left alone. `dry_run` is true by default and only reports what would be
    restored; ask the user before calling it with dry_run=false. Serato DJ Pro
    must be closed.
    """
    path = Path(journal).expanduser() if journal else serato_sync.latest_journal()

    if path is None:
        raise ToolError("There is no sync journal to undo.")

    outcome = serato_sync.undo_sync(path, dry_run=dry_run)

    return {
        "dryRun": dry_run,
        "journal": str(path),
        "filesRestored" if not dry_run else "filesThatWouldBeRestored": len(outcome.restored),
        "filesAlreadyOriginal": len(outcome.already_original),
        "filesLeftAlone": [{"file": f, "why": why} for f, why in outcome.skipped],
        "summary": (
            f"{'Would restore' if dry_run else 'Restored'} the original cues in {len(outcome.restored)} files; "
            f"{len(outcome.already_original)} were already original and {len(outcome.skipped)} were left alone."
        ),
    }
