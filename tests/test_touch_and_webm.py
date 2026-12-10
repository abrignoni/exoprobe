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
from test_rejoin import APP, FIX, TS, VIDEO, _dash_items, _exi, _one, _v3, _write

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


def test_a_copy_in_the_caches_own_package_folder_wins_over_a_differing_copy(tmp_path):
    src = _split_item(tmp_path, {f"{APP}/3f2a.uid": b""})
    names = _names(src)
    _touch_db(src, DBDIR, "3f2a", {names[2]: LATER})
    # another view of the same app's storage, holding an older state of the table
    _touch_db(src, "data/user/10/com.example.player/databases", "3f2a", {names[2]: TS + 1})
    c = _one(exoprobe.find_caches(src))
    assert c.touch_dbs == [f"{DBDIR}/{exoprobe.DB_NAME}"]
    (r,) = exoprobe.rejoin(c, tmp_path / "out")
    assert r["last_touch_recorded_ms"] == LATER


def test_differing_copies_outside_the_caches_folder_give_no_time(tmp_path):
    cache = "data/media/0/Android/data/com.example.player/cache/exo"
    data = b"".join((FIX / n).read_bytes() for n in VIDEO)
    files = {f"{cache}/1/1.0.{TS}.v3.exo": data, f"{cache}/3f2a.uid": b"",
             f"{cache}/{exoprobe.INDEX_NAME}": _exi({1: (KEY, len(data))})}
    src = _write(tmp_path / "ev", files)
    name = f"1.0.{TS}.v3.exo"
    _touch_db(src, DBDIR, "3f2a", {name: LATER})
    _touch_db(src, "data/user/10/com.example.player/databases", "3f2a", {name: TS + 1})
    c = _one(exoprobe.find_caches(src))
    assert c.touch_from is None and c.touch_dbs == []
    (r,) = exoprobe.rejoin(c, tmp_path / "out")
    assert r["last_touch_recorded_ms"] is None


def test_a_stream_takes_its_recorded_touch_from_the_pieces_it_joined_only(tmp_path):
    files = _v3(_dash_items())
    real = next(n for n in files if n.endswith(".v3.exo") and n.split("/")[-1].startswith("2.0."))
    older = real.rsplit("/", 1)[0] + f"/2.0.{TS + 1}.v3.exo"     # skipped: same position, older name
    files[older] = files[real]
    files[f"{APP}/3f2a.uid"] = b""
    src = _write(tmp_path / "ev", files)
    _touch_db(src, DBDIR, "3f2a", {real.rsplit("/", 1)[1]: LATER, older.rsplit("/", 1)[1]: LATER + 999})
    recs = exoprobe.rejoin(_one(exoprobe.find_caches(src)), tmp_path / "out")
    video = next(r for r in recs if r.get("stream") and r["kind"] == "video")
    assert video["file"].endswith(".mp4")
    assert video["last_touch_recorded_ms"] == LATER


def test_another_apps_table_with_the_same_uid_does_not_block_the_time(tmp_path):
    cache = "data/media/0/Android/data/com.example.player/cache/exo"
    data = b"".join((FIX / n).read_bytes() for n in VIDEO)
    src = _write(tmp_path / "ev", {f"{cache}/1/1.0.{TS}.v3.exo": data, f"{cache}/3f2a.uid": b"",
                                   f"{cache}/{exoprobe.INDEX_NAME}": _exi({1: (KEY, len(data))})})
    name = f"1.0.{TS}.v3.exo"
    _touch_db(src, DBDIR, "3f2a", {name: LATER})
    _touch_db(src, "data/data/com.other.app/databases", "3f2a", {name: TS + 1})
    (r,) = exoprobe.rejoin(_one(exoprobe.find_caches(src)), tmp_path / "out")
    assert r["last_touch_recorded_ms"] == LATER


def test_a_copy_that_names_none_of_the_pieces_is_not_credited(tmp_path):
    src = _split_item(tmp_path)
    names = _names(src)
    _touch_db(src, DBDIR, "aa", {names[2]: LATER})
    # table bb names a piece only in another user's copy; the cache's own copy of
    # bb names none, so bb gives nothing and is not listed
    _touch_db(src, DBDIR, "bb", {"other.0.1.v3.exo": TS})
    _touch_db(src, "data/user/10/com.example.player/databases", "bb", {names[0]: TS + 1})
    c = _one(exoprobe.find_caches(src))
    assert "aa" in c.touch_from and "bb" not in c.touch_from
    assert c.touch_dbs == [f"{DBDIR}/{exoprobe.DB_NAME}"]


def test_a_database_outside_any_app_folder_still_gives_the_time(tmp_path):
    src = _split_item(tmp_path, {f"{APP}/3f2a.uid": b""})
    names = _names(src)
    _touch_db(src, "loose/copies", "3f2a", {names[2]: LATER})
    (r,) = exoprobe.rejoin(_one(exoprobe.find_caches(src)), tmp_path / "out")
    assert r["last_touch_recorded_ms"] == LATER
