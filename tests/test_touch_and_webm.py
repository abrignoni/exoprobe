"""The touch times SimpleCache's file index records, and WebM files with no Cluster.

The file index is the ``ExoPlayerCacheFileMetadata<uid>`` table CacheFileMetadataIndex
creates (androidx/media 1.11.1): one row per piece file, by name, with the last time
SimpleCache committed or touched it. The WebM files are built element by element from
RFC 8794 (EBML) and the Matroska element IDs.
"""

# ``(r,) = rejoin(...)`` asserts exactly one record; pylint cannot see the list's length.
# pylint: disable=unbalanced-tuple-unpacking

import sqlite3
import struct
from pathlib import Path

import exoprobe
from test_rejoin import APP, FIX, TS, VIDEO, _one, _v3, _write

KEY = "https://media.example.net/clip.mp4"
DBDIR = "data/data/com.example.player/databases"


def _split_item(tmp_path, extra: dict | None = None) -> Path:
    data = b"".join((FIX / n).read_bytes() for n in VIDEO)
    third = len(data) // 3
    files = _v3({KEY: data}, pieces={KEY: [(0, third), (third, third), (2 * third, len(data))]})
    files.update(extra or {})
    return _write(tmp_path / "ev", files)


def _touch_db(src: Path, folder: str, uid: str, rows: dict) -> None:
    db = src / folder / exoprobe.DB_NAME
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute(f'CREATE TABLE "ExoPlayerCacheFileMetadata{uid}" '
                "(name TEXT PRIMARY KEY NOT NULL, length INTEGER NOT NULL, "
                "last_touch_timestamp INTEGER NOT NULL)")
    con.executemany(f'INSERT INTO "ExoPlayerCacheFileMetadata{uid}" VALUES (?, 1, ?)', rows.items())
    con.commit()
    con.close()


# A touch an hour after the last piece was written.
LATER = TS + 3_600_000


def _names(src: Path) -> list[str]:
    return sorted(p.name for p in src.rglob("*.v3.exo"))


def test_the_file_index_named_by_the_uid_file_gives_the_recorded_touch(tmp_path):
    src = _split_item(tmp_path, {f"{APP}/3f2a.uid": b""})
    names = _names(src)
    _touch_db(src, DBDIR, "3f2a", {names[0]: LATER, names[1]: TS + 11})
    c = _one(exoprobe.find_caches(src))
    assert c.touch_from == f"{exoprobe.DB_NAME} table {exoprobe.FILE_TABLE_PREFIX}3f2a"
    (r,) = exoprobe.rejoin(c, tmp_path / "out")
    assert r["last_touched_ms"] == TS + 12            # from the piece names, unchanged
    assert r["last_touch_recorded_ms"] == LATER       # the latest the table records
    assert r["touch_from"] == c.touch_from


def test_with_no_uid_file_the_same_apps_table_is_matched_by_piece_file_name(tmp_path):
    src = _split_item(tmp_path)
    _touch_db(src, DBDIR, "77", {_names(src)[2]: LATER, "9.0.1.v3.exo": LATER + 5})
    c = _one(exoprobe.find_caches(src))
    assert "matched by piece file name" in c.touch_from
    (r,) = exoprobe.rejoin(c, tmp_path / "out")
    assert r["last_touch_recorded_ms"] == LATER       # a row naming no piece is not used


def test_another_apps_table_is_not_matched_by_name(tmp_path):
    src = _split_item(tmp_path)
    _touch_db(src, "data/data/com.other.app/databases", "77", {_names(src)[2]: LATER})
    c = _one(exoprobe.find_caches(src))
    assert c.touch_from is None
    (r,) = exoprobe.rejoin(c, tmp_path / "out")
    assert r["last_touch_recorded_ms"] is None


def test_a_uid_file_with_no_table_of_its_own_is_not_matched_by_name(tmp_path):
    src = _split_item(tmp_path, {f"{APP}/3f2a.uid": b""})
    _touch_db(src, DBDIR, "77", {_names(src)[2]: LATER})
    c = _one(exoprobe.find_caches(src))
    assert c.touch_from is None
    (r,) = exoprobe.rejoin(c, tmp_path / "out")
    assert r["last_touch_recorded_ms"] is None


def test_no_database_gives_no_recorded_touch(tmp_path):
    (r,) = exoprobe.rejoin(_one(exoprobe.find_caches(_split_item(tmp_path))), tmp_path / "out")
    assert r["last_touch_recorded_ms"] is None and r["touch_from"] is None


def _el(eid: int, payload: bytes, *, unknown: bool = False) -> bytes:
    """An EBML element: its ID with the marker bits, an 8-byte size, the payload."""
    ident = eid.to_bytes((eid.bit_length() + 7) // 8, "big")
    size = b"\x01\xff\xff\xff\xff\xff\xff\xff" if unknown else b"\x01" + struct.pack(">Q", len(payload))[1:]
    return ident + size + payload


HEADER = _el(0x1A45DFA3, _el(0x4282, b"webm"))                       # EBML, DocType
SEEKHEAD = _el(0x114D9B74, _el(0x4DBB, _el(0x53AB, bytes.fromhex("1f43b675"))
                                    + _el(0x53AC, b"\x00\x00\x10\x00")))   # Seek to a Cluster
INFO = _el(0x1549A966, _el(0x2AD7B1, b"\x0f\x42\x40"))                # Info, TimestampScale
TRACKS = _el(0x1654AE6B, _el(0xAE, _el(0xD7, b"\x01")))              # Tracks, TrackEntry
CLUSTER = _el(0x1F43B675, _el(0xE7, b"\x00") + _el(0xA3, b"\x81\x00\x00\x80frame"))


def test_webm_layout_finds_a_cluster_and_is_not_fooled_by_the_seek_head(tmp_path):
    cases = {
        "init.webm": HEADER + _el(0x18538067, SEEKHEAD + INFO + TRACKS),
        "whole.webm": HEADER + _el(0x18538067, SEEKHEAD + INFO + TRACKS + CLUSTER),
        "live.webm": HEADER + _el(0x18538067, INFO + TRACKS + CLUSTER, unknown=True),
        # the Segment declares more than the file holds, as a header cached alone does
        "header_only.webm": HEADER + _el(0x18538067, SEEKHEAD + INFO + TRACKS + b"\x00" * 4096)[:-4096],
        "mp4.webm": (FIX / "init-0.mp4").read_bytes(),
        "empty.webm": b"",
    }
    got = {}
    for name, data in cases.items():
        (tmp_path / name).write_bytes(data)
        got[name] = exoprobe.webm_layout(tmp_path / name)
    assert bytes.fromhex("1f43b675") in cases["init.webm"]    # a byte search would say Cluster
    assert got == {"init.webm": {"cluster": False}, "whole.webm": {"cluster": True},
                   "live.webm": {"cluster": True}, "header_only.webm": {"cluster": False},
                   "mp4.webm": None, "empty.webm": None}
