"""The real writer's SQL for editing cues, run against an in-memory SQLite database (no Rekordbox, no SQLCipher)."""

import json
from types import SimpleNamespace

import pytest

sqlalchemy = pytest.importorskip("sqlalchemy")
sqlalchemy_orm = pytest.importorskip("sqlalchemy.orm")

from cuebridge.services.rekordbox.db import DatabaseError, PyrekordboxWriter  # noqa: E402

JSON_STAMP = "2026-01-01T00:00:00.000+00:00"


def cue_row(cue_id, kind, ms, content="c1"):
    return {
        "ID": cue_id, "ContentID": content, "InMsec": ms, "InFrame": int(ms * 0.15), "InMpegFrame": 7, "InMpegAbs": 9,
        "OutMsec": -1, "OutFrame": 0, "OutMpegFrame": 0, "OutMpegAbs": 0, "Kind": kind, "Color": -1,
        "ColorTableIndex": 0, "ActiveLoop": None, "Comment": None, "BeatLoopSize": None, "ContentUUID": "u-" + content,
        "UUID": "uuid-" + cue_id, "created_at": "2026-01-01 00:00:00.000 +00:00", "updated_at": "2026-01-01 00:00:00.000 +00:00",
    }


def json_entry(row):
    keys = PyrekordboxWriter._CUE_JSON_FIELDS
    return {k: (JSON_STAMP if k in ("created_at", "updated_at") else row[k]) for k in keys if row.get(k) is not None}


@pytest.fixture
def writer():
    engine = sqlalchemy.create_engine("sqlite://")
    session = sqlalchemy_orm.Session(engine)
    session.execute(sqlalchemy.text(
        'create table djmdCue ("ID" text, "ContentID" text, "InMsec" int, "InFrame" int, "InMpegFrame" int, '
        '"InMpegAbs" int, "OutMsec" int, "OutFrame" int, "OutMpegFrame" int, "OutMpegAbs" int, "Kind" int, '
        '"Color" int, "ColorTableIndex" int, "ActiveLoop" int, "Comment" text, "BeatLoopSize" int, '
        '"CueMicrosec" int, "InPointSeekInfo" text, "OutPointSeekInfo" text, "ContentUUID" text, "UUID" text, '
        '"rb_data_status" int, "rb_local_data_status" int, "rb_local_deleted" int, "rb_local_synced" int, '
        '"usn" int, "rb_local_usn" int, "created_at" text, "updated_at" text)'
    ))
    session.execute(sqlalchemy.text(
        'create table contentCue ("ID" text, "ContentID" text, "Cues" text, "rb_cue_count" int, "UUID" text, '
        '"rb_data_status" int, "rb_local_data_status" int, "rb_local_deleted" int, "rb_local_synced" int, '
        '"usn" int, "rb_local_usn" int, "created_at" text, "updated_at" text)'
    ))
    session.execute(sqlalchemy.text('create table djmdContent ("ID" text, "UUID" text)'))
    session.execute(sqlalchemy.text("insert into djmdContent values ('c1', 'u-c1'), ('c2', 'u-c2')"))
    writer = PyrekordboxWriter(SimpleNamespace(session=session))
    rows = [cue_row("k1", 1, 1000), cue_row("k2", 0, 5000), cue_row("k3", 2, 9000), cue_row("k9", 1, 0, "c2")]

    for row in rows:
        writer._insert("djmdCue", row)

    writer._insert("contentCue", {
        "ID": "cc1", "ContentID": "c1", "Cues": json.dumps([json_entry(r) for r in rows[:3]], separators=(",", ":")),
        "rb_cue_count": 3, "UUID": "x", "created_at": "t", "updated_at": "t",
    })
    return writer


def table(writer, name="djmdCue", content="c1"):
    return sorted(
        (r["Kind"], r["InMsec"]) if name == "djmdCue" else (r["Cues"], r["rb_cue_count"])
        for r in writer._rows(name, "ContentID", content)
    )


def json_cues(writer):
    (row,) = writer._rows("contentCue", "ContentID", "c1")
    return sorted((e["Kind"], e["InMsec"]) for e in json.loads(row["Cues"])), row["rb_cue_count"]


def test_edit_changes_the_rows_and_the_json_copy_the_same_way(writer):
    writer.edit_cues("c1", adds=[(3, 7000)], moves=[("k1", 1500)], removes=["k2"])

    assert table(writer) == [(1, 1500), (2, 9000), (3, 7000)]
    assert json_cues(writer) == ([(1, 1500), (2, 9000), (3, 7000)], 3)
    moved = writer._rows("djmdCue", "ID", "k1")[0]
    assert (moved["InFrame"], moved["InMpegFrame"], moved["InMpegAbs"]) == (225, 0, 0)


def test_another_track_is_never_touched(writer):
    writer.edit_cues("c1", adds=[], moves=[], removes=["k1", "k2", "k3"])

    assert table(writer, content="c2") == [(1, 0)] and table(writer) == []


def test_a_cue_from_another_track_is_refused_and_nothing_changes(writer):
    with pytest.raises(DatabaseError, match="isn't on track"):
        writer.edit_cues("c1", adds=[], moves=[], removes=["k9"])

    assert table(writer, content="c2") == [(1, 0)] and len(table(writer)) == 3


def test_a_loop_is_refused(writer):
    writer._sql('update "djmdCue" set "OutMsec" = 4000 where "ID" = \'k1\'')

    with pytest.raises(DatabaseError, match="loop"):
        writer.edit_cues("c1", adds=[], moves=[("k1", 1500)], removes=[])


def test_restore_puts_back_every_row_and_the_json_copy(writer):
    before_rows = writer._rows("djmdCue", "ContentID", "c1")
    before_json = writer._rows("contentCue", "ContentID", "c1")
    token = writer.edit_cues("c1", adds=[(3, 7000)], moves=[("k1", 1500)], removes=["k2"])

    writer.restore_cues("c1", json.loads(json.dumps(token)))

    assert sorted(writer._rows("djmdCue", "ContentID", "c1"), key=lambda r: r["ID"]) == sorted(before_rows, key=lambda r: r["ID"])
    assert writer._rows("contentCue", "ContentID", "c1") == before_json


def test_restore_removes_a_json_copy_that_edit_created(writer):
    writer._sql('delete from "contentCue"')
    token = writer.edit_cues("c1", adds=[(3, 7000)], moves=[], removes=[])
    assert len(writer._rows("contentCue", "ContentID", "c1")) == 1

    writer.restore_cues("c1", token)

    assert writer._rows("contentCue", "ContentID", "c1") == []
    assert [(r["Kind"], r["InMsec"]) for r in writer._rows("djmdCue", "ContentID", "c1")].count((3, 7000)) == 0
