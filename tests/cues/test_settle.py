import pytest
from serato_helpers import BPMLOCK, COLOR, make_wav, rb_cue, rb_track

from cuebridge.services.cues import settle
from cuebridge.services.cues.sync_record import HOT, CuePair
from cuebridge.services.serato import sync
from cuebridge.services.serato.markers import CueEntry


@pytest.fixture(autouse=True)
def safe_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEBRIDGE_HOME", str(tmp_path / "cuebridge-home"))
    monkeypatch.setattr(sync, "is_serato_running", lambda: False)


def wav(tmp_path, *cues):
    return make_wav(tmp_path / "a.wav", [COLOR, *cues, BPMLOCK])


def test_a_written_file_that_agrees_gives_a_record(tmp_path):
    path = wav(tmp_path, CueEntry(0, 1500, "#cc0000"), CueEntry(3, 9000, "#cc0000"))
    track = rb_track(path, rb_cue(slot=0, ms=1000))
    assert settle.record_after_write(track, path) is None  # not written yet: still a choice

    plan = sync.build_sync_plan([track])
    sync.apply_sync_plan(plan)
    record = settle.record_after_write(track, path)

    assert record is not None
    assert record.pairs == (CuePair(HOT, 0, 1000, 1000),)
    assert record.serato_only == ()  # Rekordbox won, so the extra Serato cue is gone


def test_a_file_that_cannot_be_read_is_never_remembered(tmp_path):
    track = rb_track(make_wav(tmp_path / "plain.wav"), rb_cue(slot=0, ms=1000))

    assert settle.record_after_write(track, tmp_path / "plain.wav") is None
    assert settle.record_after_write(track, tmp_path / "missing.wav") is None
