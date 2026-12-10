# CueBridge

CueBridge keeps a DJ library in step across **Apple Music** (tracks and playlists), **Rekordbox** and **Serato** (both hold cues and beatgrids; Rekordbox also makes USB sets). The goal is that you can work in either program and a sync brings the other up to date. [That two-way sync isn't built yet](#the-goal-two-way-sync). It's an **MCP server**, so an AI assistant can read the libraries, compare them and carefully make changes. You can use it from Claude Code or from its own terminal agent. It's a personal tool, built around one setup.

Your files stay on your machine, but whatever the assistant is shown (track names, file paths, playlists, cues) goes to its provider. The built-in agent uses **OpenAI**.

## What it does

Early development, used on one real library. There are 36 tools; results are paged (at most 100 per call).

| Area | Tools |
| --- | --- |
| Check everything | `check_sync_status` (read-only: tracks, playlist contents, order and repeats, files, and cues, including cues only in Serato; says how to fix each difference) |
| Read and search | `load_apple_music_library` (live from the Music app, or an XML), `get_playlist_tracks`, `load_rekordbox_library`, `search_tracks`, `get_track_cues`, `find_tracks_without_cues` (the last three read the live database, or a loaded XML export if it can't be read) |
| Compare and audit | `compare_libraries`, `list_library_differences`, `find_missing_files`, `compare_cues`, `audit_music_library`, `report_two_way_sync` (where a two-way cue sync would stand; it can't copy cues) |
| Two-way sync choices | `keep_serato_only_cues` (remembers cues that stay only in Serato; writes just CueBridge's own record, which `sync_cues_to_serato` reads and respects), `settle_two_way_choices_with_rekordbox` (answers "Rekordbox wins" for named tracks that need a choice: rewrites their Serato tags, then remembers them if they agree; one undo for both), `remember_agreed_cues` (saves what already agrees, so later edits can be carried; writes only CueBridge's record), `sync_cues_both_ways` (carries cue additions, edits and deletions between Rekordbox and Serato for tracks that need no choice; one approval, one undo) |
| Cues to Serato | `sync_cues_to_serato` writes Rekordbox's cues into MP3 and WAV tags; Rekordbox wins |
| Cues in Rekordbox | `copy_serato_cues_to_rekordbox` (Serato's hot cues, only into tracks with none in Rekordbox; says what to check by hand if it used estimated timing), `set_default_cue` (hot cue A at 0:00 on tracks with no cue in Rekordbox, once their files are confirmed to have no Serato cues), `duplicate_memory_cues_to_hot_cues`. The first two can be limited to a few tracks for a trial |
| Playlists | `sync_playlists_to_rekordbox` (updates existing playlists), `export_playlists_for_rekordbox` (XML import, for new tracks and playlists) |
| Repairs | `fix_moved_files_in_rekordbox`, `report_stale_duplicates`, `create_review_playlists`, `clean_up_stale_duplicates` |
| Undo | eight `undo_*` tools, one for each writer above except the XML export (`undo_two_way_changes` reverses a settle or two-way run: Rekordbox, files and record together, and for a two-way run also puts back the program you edited) |
| Experimental | `analyze_beatgrid`: read-only BPM and first-beat estimate, not accurate enough yet to write grids from |

Not built: merging Serato cues into tracks that already have Rekordbox cues, copying cue colors, names or loops from Serato, M4A, AIFF and FLAC cues (skipped), tag editing, and reading or writing Serato's playlists and crates. The [roadmap](docs/ROADMAP.md) has what's done, what's unverified in the real apps and what's next.

## The goal: two-way sync

Apple Music holds tracks and playlists. Cues and beatgrids should be the same in Rekordbox and Serato, whichever one you changed them in.

| | Today | Goal |
| --- | --- | --- |
| Cues, Rekordbox to Serato | MP3 and WAV, no loops; Rekordbox wins | Additions, edits and deletions carry over |
| Cues, Serato to Rekordbox | Hot cues only, into tracks with no Rekordbox cue or loop | Additions, edits and deletions carry over |
| Beatgrids | Not written or synced | Sync both ways |
| Changed in both | No detection; the direction you run decides what's possible | Reported for you to choose |

The goal is a sync you run, not a live link: you close the app being written to, check the dry run and approve it. "The same" is limited to what both programs can store, and some things (such as loops, and timing on some MP3s) need rules or checks by hand. Hot cues come first and keep their slots; Rekordbox memory cues take the Serato slots left free by Rekordbox's hot cues and hot loops, as today's sync does by default. Memory cues that don't fit are reported. The plan is in the [roadmap](docs/ROADMAP.md), section 15.

## Setup

Needs Python 3.10 or newer, plus Node 20 or newer for the built-in agent's screen.

```bash
make setup      # .venv, dependencies and dev tools
make check      # ruff, Python tests and screen tests
```

Optional extras:

- **Rekordbox database** (needed to write to it, and to read it live): run `brew install sqlcipher`, then `make setup-db`.
- **Beatgrid analysis:** `.venv/bin/pip install -e ".[beatgrid]"`. `make eval-beatgrid ARGS="<music folder> --limit 100"` scores it against Serato's grids.

A Rekordbox XML export (**File → Export Collection in xml format**) is only needed by `compare_libraries`, `list_library_differences`, `find_missing_files` and `export_playlists_for_rekordbox`, and as a fallback when the database can't be read.

### Use it from Claude Code

From the repository root:

```bash
claude mcp add --scope local cuebridge -e "PYTHONPATH=$(pwd)/src" -- "$(pwd)/.venv/bin/python" -m cuebridge.mcp_server
```

Any MCP client can run the same stdio command. Claude Desktop is untested.

### Use the built-in agent

Set `OPENAI_API_KEY` in your shell or in `.env` (ignored by git, but Dropbox will sync it). `CUEBRIDGE_MODEL` optionally picks the model. Then run `make agent`. Type at the `>` prompt; the up arrow recalls earlier requests, and `exit` quits.

## Example prompts

> Are Apple Music, Rekordbox and Serato in sync?

> Load my Apple Music library and tell me which tracks are in no playlist.

> Do a dry run of sync_cues_to_serato and show me which files would change.

> Dry run copying Serato's cues to Rekordbox for two or three tracks, and show me the cue times.

## Safety

The tools that change something follow one pattern:

- **Dry run by default.** Nothing is written until `dry_run=false`.
- **Guarded writes.** Edits to Rekordbox's database and Serato's tags require Rekordbox or Serato DJ Pro (respectively) to be closed, keep a backup or the original bytes, write a journal, read the result back, and can be undone. Most also require the counts or files from the dry run.
- **Serato cues.** In a sync Rekordbox wins, so on a track with Rekordbox cues, other Serato cues are removed. The sync's dry run counts what it would remove or move. `set_default_cue` leaves a track alone if its file has Serato cues or can't be checked (so far only MP3 and WAV can be), and `check_sync_status` reports tracks with cues only in Serato.
- **The XML export** only edits the XML file you import into Rekordbox. It has no undo tool.
- **Approval.** The built-in agent refuses a real change unless the same call's dry run happened before your latest message. It then asks Yes or No, starting on No, and shows what that dry run said. This is enforced in Python (`agent/runner.py`, `agent/previews.py`); neither the model nor the screen can skip it. In other clients, you rely on that client's permission prompts.

Cues added to Rekordbox's database by the three cue tools haven't been confirmed in the app yet: that it opens the database properly and that the cues sit where they should.

## How it works

There are three processes:

```
┌─ Screen (Node, Ink) ─┐        ┌─ Agent (Python) ─────┐        ┌─ MCP server (Python) ─┐
│ src/ui/              │ JSON   │ agent/runner.py      │  MCP   │ mcp_server.py         │
│ draws, takes keys    │◄──────►│ model loop, history, │◄──────►│ tools/ → services/    │
│                      │ lines  │ approval rule        │ stdio  │ does the real work    │
└──────────────────────┘        └──────────┬───────────┘        └───────────┬───────────┘
                                           │ HTTPS                          │
                                      OpenAI API                 Music, Rekordbox, audio files
```

**The model chooses, the agent gates, the server acts and the screen displays.** With Claude Code, it replaces the screen and the agent; the server is the same.

### From prompt to answer

1. The screen sends your message to the agent as one line of JSON (`agent/protocol.py` lists every message).
2. The agent calls the model with its prompt (the shared rules in `instructions.py`, which the MCP server also sends, plus two of its own), the conversation (including earlier tool results) and every tool's name, description and argument schema.
3. The model picks a tool. There is no router in our code: it chooses from the **docstrings** and **type hints**.
4. The agent pauses every tool not marked read-only, then reads the arguments. Dry runs continue silently. A real change (`dry_run=false`) is refused unless its dry run came before your latest message; otherwise it asks you. Unreadable arguments are refused.
5. The server runs it: a thin function in `tools/` calls the logic in `services/`. The result goes back to the model.
6. The model calls another tool or answers (at most 40 model turns per run). The reply arrives all at once, with no streaming.

The screen turns events into state (`lib/state.ts`) and draws it: a spinner, a line per tool with its arguments, time and ✓ or ✗, the approval panel, the reply as Markdown, and the tokens it used.

### Current limitations of the agent

- Apart from the dry-run result in the approval panel, the screen never receives tool results, so what you read in a reply is the model's retelling.
- That panel shows what the dry run said at the time, shortened. The tools' own expected counts are what catch a library that changed since.
- If a turn fails, it's left out of the history, so the model forgets any write made in it (and any dry run, which then has to be repeated).
- To slow history's growth, large tool results older than the last two turns are shortened to a note with the tool's summary; unused dry runs, errors and refusals stay whole (`agent/history.py`). Messages and replies are never trimmed, and nothing is saved. SDK tracing is off.

### Where to look

| Problem | Look in |
| --- | --- |
| Wrong tool or arguments | tool docstrings, type hints, `instructions.py` |
| Approval behaviour | `agent/runner.py` and the tool's annotations |
| Wrong result | `tools/`, then `services/` |
| Wrong display | `src/ui/lib/state.ts` and `src/ui/components/` |

### Design choices

- **Read live, keep no copy** of the library. Apple Music owns tracks and playlists. For cues, the Rekordbox-to-Serato sync currently treats Rekordbox as the owner; two-way sync would replace that rule, and would need a saved record of the last sync (not a copy of the library).
- **Only playlisted tracks matter** when comparing or transferring to Rekordbox.
- **Edit the database, not the XML**, because an XML import can create a playlist but not update one.
- **Never guess.** Tracks are matched by path, then file name, then title, artist and duration; unclear matches are only reported.
- **MP3 timing** differs between Rekordbox and Serato depending on the file's headers, so the cue sync corrects it per file.

## Layout

```
src/cuebridge/   tools/ (MCP tools), services/ (logic, by area), agent/, mcp_server.py, models.py
src/ui/          the agent's screen (Ink, TypeScript)
tests/           mirrors src/cuebridge; never touches the real Rekordbox database
evals/           beatgrid accuracy against Serato's grids
docs/ROADMAP.md  status and next steps
```
