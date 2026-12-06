# CueBridge

A personal MCP server that keeps one DJ library in step. **Apple Music** holds tracks and playlists. **Rekordbox** (which also makes USB sets) and **Serato** both hold cues and beatgrids; Serato keeps them in the audio files' tags. Claude Code and the built-in agent (`make agent`, OpenAI) are both clients of the same server.

**Goal:** cues and beatgrids sync both ways, so a change made in either program reaches the other at the next sync, whichever one was used. **This isn't built yet** (`docs/ROADMAP.md`, section 15). Today cues go from Rekordbox to Serato, or from Serato only into tracks with no Rekordbox cue or loop, and no tool writes or syncs beatgrids. The rules below describe today's behaviour and apply until the code changes.

Status, known issues, unverified behaviour and next steps are in `docs/ROADMAP.md`. It is long: read the part about your task before working on a feature, and update it afterwards. `README.md` explains setup and how a request flows through the app.

## Commands

- `make setup`, then `make setup-db` (Rekordbox database packages; needs `brew install sqlcipher`)
- `make check`: ruff, the Python tests and the screen's typecheck and tests. Run it before calling work done.
- `make agent`: the terminal agent. It has to be restarted to pick up code changes, and so does any other client's server process.

## Layout

- `src/cuebridge/tools/`: thin MCP tools. New ones are also exported in `mcp_server.py` and listed in `tests/server/test_mcp_server.py`.
- `src/cuebridge/services/`: the logic, by area.
- `src/cuebridge/agent/`: model loop, approval rule (`previews.py`), history trimming (`history.py`), token counts.
- `src/cuebridge/instructions.py`: the rules both clients give the model. Tool docstrings and type hints are also what the model chooses tools from.
- `src/ui/`: the Ink screen. It only displays; approval is enforced in Python.

## Safety rules: these tools touch real files

- On the real libraries, run only reads and dry runs unless the user asks for a real change.
- A tool that changes anything is not marked read-only (that is how the agent gates it) and takes `dry_run`, defaulting to true.
- Database and audio-tag writes need the owning app closed, keep a backup or the original bytes, write a journal, read the result back and can be undone. Follow the existing writers.
- Tests must never read or write the real libraries or the real undo folder. Use the fakes, temporary files and `CUEBRIDGE_HOME`.
- An empty selection means nothing, never everything: test `is not None`, not truthiness.
- In a Serato sync Rekordbox wins and removes other Serato cues on that track. Anything that adds a Rekordbox cue must protect Serato-only cues, and doubt (an unreadable file) counts as "may have cues".
- Don't call a cue's position verified because the two conversions agree. For estimated MP3 timing the sync ignores 30 ms, so only a check in the apps counts.
- Trimming history must never shorten an unused dry run, or a failed or refused call: the approval rule reads them.

## Library rules

- Only tracks in a playlist matter. Ignore Apple Music tracks in no playlist when comparing or transferring to Rekordbox.
- Never guess a track match: report unclear ones.

## Gotchas

- CI installs only `.[dev]`. The server must start without the optional extras (`beatgrid`, `rekordbox-db`), so import them lazily and have their tests skip. A local virtualenv with the extras hides mistakes here.
- The GitHub repository is public: keep secrets and personal details out of committed files.
- The repository is in Dropbox, which has replaced `Makefile`, `README.md` and `.gitignore` with "conflicted copy" files before.
