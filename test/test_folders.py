"""Tests for the Spotify desktop folder reader (spotify_folders.py).

Builds a synthetic LevelDB table (footer + index + data block) holding a
rootlist blob and pinned keys, and checks the parsed folder tree.
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
for p in (SRC, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import spotify_folders as sf  # noqa: E402


# ---------------------------------------------------------------------------
# helpers to build a tiny LevelDB table
# ---------------------------------------------------------------------------

def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _block(entries: list[tuple[bytes, bytes]]) -> bytes:
    """A leveldb block with prefix compression + restart array (1 restart at 0)."""
    buf = bytearray()
    last = b""
    for key, value in entries:
        shared = 0
        while shared < len(last) and shared < len(key) and last[shared] == key[shared]:
            shared += 1
        unshared = key[shared:]
        buf += _varint(shared) + _varint(len(unshared)) + _varint(len(value))
        buf += unshared + value
        last = key
    buf += struct.pack("<I", 0)          # one restart at offset 0
    buf += struct.pack("<I", 1)          # restart count
    return bytes(buf)


def _handle(offset: int, size: int) -> bytes:
    return _varint(offset) + _varint(size)


def make_table(entries: list[tuple[bytes, int, bytes]], compression: int = 0) -> bytes:
    """Build a LevelDB ``.ldb`` with the given (user_key, seq, value) entries.

    Keys are sorted by the *internal* key (user key + trailer) like LevelDB
    does; each internal key has the 8-byte trailer (type 1 = value, then seq).
    """
    internal = sorted((k + bytes([1]) + seq.to_bytes(7, "little"), v) for k, seq, v in entries)
    data_block = _block(internal)
    out = bytearray()
    # data block at offset 0
    out += data_block
    out.append(compression)
    out += struct.pack("<I", 0)  # (fake) checksum
    if compression == 1:
        raise NotImplementedError("tests only build uncompressed blocks")
    # index block: key = last internal key, value = handle to data block
    index_block = _block([(internal[-1][0], _handle(0, len(data_block)))])
    index_off = len(out)
    out += index_block
    out.append(0)
    out += struct.pack("<I", 0)
    # metaindex (empty) + footer
    meta_off = len(out)
    out += _block([]) + b"\x00" + struct.pack("<I", 0)
    footer = (_handle(meta_off, 10) + _handle(index_off, len(index_block)))
    footer = footer + b"\x00" * (40 - len(footer)) + sf._MAGIC
    out += footer
    return bytes(out)


def rootlist_blob(entries: list[str]) -> bytes:
    """Build a rootlist blob in the same poc-ish format as Spotify's."""
    out = bytearray(b"\n\x18\x00\x00\x00\x00" + b"\x00" * 20)
    for uri in entries:
        u = uri.encode("utf-8")
        item = b"\n" + _varint(len(u)) + u + b"\x12\x07\x10" + b"\x00" * 5
        out += b"\x1a" + _varint(len(item)) + item
    return bytes(out)


ROOTLIST = [
    "spotify:playlist:rootOnly",
    "spotify:start-group:aaaa1111aaaa1111:My+Folder",
    "spotify:playlist:inFolder1",
    "spotify:start-group:bbbb2222bbbb2222:Sub%2FFolder",
    "spotify:playlist:nestedInSub",
    "spotify:end-group:bbbb2222bbbb2222",
    "spotify:playlist:inFolder2",
    "spotify:end-group:aaaa1111aaaa1111",
    "spotify:start-group:cccc3333cccc3333:Pinned+Folder",
    "spotify:playlist:pinnedOne",
    "spotify:playlist:pinnedTwo",
    "spotify:end-group:cccc3333cccc3333",
]


def pinned_key(uri: str) -> bytes:
    u = uri.encode("utf-8")
    # key looks like: !col#ylpin#<varint len><uri>#
    return b"!col#ylpin#" + _varint(len(u)) + u + b"#"


def rootlist_key(user: str) -> bytes:
    return f"!pl#slc#/spotify:user:{user}:rootlist#".encode()


class ParseRootlistTests(unittest.TestCase):
    def test_tree_structure(self):
        tree = sf.parse_rootlist(rootlist_blob(ROOTLIST))
        types = [(n["type"], n.get("name") or n.get("id")) for n in tree]
        self.assertEqual(types, [
            ("playlist", "rootOnly"),
            ("folder", "My Folder"),
            ("folder", "Pinned Folder"),
        ])
        folder = tree[1]
        self.assertEqual(folder["id"], "aaaa1111aaaa1111")
        self.assertEqual([c.get("name") or c.get("id") for c in folder["children"]],
                         ["inFolder1", "Sub/Folder", "inFolder2"])
        sub = folder["children"][1]
        self.assertEqual(sub["type"], "folder")
        self.assertEqual(sub["children"], [{"type": "playlist", "id": "nestedInSub"}])
        self.assertEqual([c["id"] for c in tree[2]["children"]], ["pinnedOne", "pinnedTwo"])

    def test_unbalanced_groups_do_not_crash(self):
        blob = rootlist_blob(["spotify:start-group:f1:Oops", "spotify:playlist:p1",
                              "spotify:end-group:f1", "spotify:end-group:f1"])
        tree = sf.parse_rootlist(blob)
        self.assertEqual(len(tree), 1)
        self.assertEqual(tree[0]["name"], "Oops")

    def test_pinned_keys(self):
        keys = [pinned_key("spotify:folder:cccc3333cccc3333"),
                pinned_key("spotify:playlist:rootOnly"),
                b"!pl#slc#somethingelse"]
        pinned = sf._pinned_from_keys(keys)
        self.assertEqual(pinned, ["spotify:folder:cccc3333cccc3333", "spotify:playlist:rootOnly"])


class ReadDbTests(unittest.TestCase):
    def _db(self, entries, mtime_shift=0.0):
        tmp = tempfile.mkdtemp(prefix="po-ldb-")
        user_dir = os.path.join(tmp, "user42-user", "primary.ldb")
        os.makedirs(user_dir)
        path = os.path.join(user_dir, "000123.ldb")
        with open(path, "wb") as fh:
            fh.write(make_table(entries))
        try:
            os.utime(path, (1700000000 + mtime_shift, 1700000000 + mtime_shift))
        except OSError:
            pass
        return tmp, user_dir

    def test_read_db_parses_table(self):
        entries = [
            (rootlist_key("user42"), 10, rootlist_blob(ROOTLIST)),
            (pinned_key("spotify:folder:cccc3333cccc3333"), 11, b"\x00"),
            (b"unrelated#key", 12, b"x"),
        ]
        _, db = self._db(entries)
        blob, user, pinned = sf._read_db(db)
        self.assertEqual(user, "user42")
        self.assertIsNotNone(blob)
        self.assertEqual(len(sf.parse_rootlist(blob)), 3)
        self.assertEqual(pinned, ["spotify:folder:cccc3333cccc3333"])

    def test_newest_table_wins(self):
        tmp = tempfile.mkdtemp(prefix="po-ldb-")
        user_dir = os.path.join(tmp, "user42-user", "primary.ldb")
        os.makedirs(user_dir)
        old = rootlist_blob(["spotify:playlist:oldOne"])
        new = rootlist_blob(["spotify:playlist:newOne"])
        p_old = os.path.join(user_dir, "000100.ldb")
        p_new = os.path.join(user_dir, "000101.ldb")
        with open(p_old, "wb") as fh:
            fh.write(make_table([(rootlist_key("user42"), 1, old)]))
        with open(p_new, "wb") as fh:
            fh.write(make_table([(rootlist_key("user42"), 2, new)]))
        os.utime(p_old, (1700000000, 1700000000))
        blob, user, pinned = sf._read_db(user_dir)
        self.assertEqual(sf.parse_rootlist(blob), [{"type": "playlist", "id": "newOne"}])

    def test_load_folders_with_explicit_dir(self):
        _, db = self._db([
            (rootlist_key("user42"), 10, rootlist_blob(ROOTLIST)),
            (pinned_key("spotify:folder:cccc3333cccc3333"), 11, b"\x00"),
        ])
        data = sf.load_folders(db_dir=db)
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["user"], "user42")
        self.assertEqual(data["pinned"], ["spotify:folder:cccc3333cccc3333"])
        self.assertEqual(len(data["tree"]), 3)
        self.assertIn("3 folder", sf.summarize(data))
        self.assertIn("1 pinned", sf.summarize(data))

    def test_load_folders_missing_dir(self):
        data = sf.load_folders(db_dir=os.path.join(tempfile.gettempdir(), "no-such-po-dir-xyz"))
        self.assertFalse(data["ok"])
        self.assertEqual(data["tree"], [])
        self.assertEqual(data["pinned"], [])

    def test_snappy_literal_and_copy(self):
        # literal "hello" + copy(off=5, len=5) -> "hellohello"
        raw = b"hello"
        literal = bytes([(len(raw) - 1) << 2]) + raw
        # copy with 1-byte offset: type 1, len 5 (len-4 = 1), offset high 3 bits 0, low byte 5
        copy = bytes([1 | ((5 - 4) << 2) | (0 << 5), 5])
        block = _varint(10) + literal + copy
        self.assertEqual(sf._snappy_uncompress(block), b"hellohello")


if __name__ == "__main__":
    unittest.main(verbosity=2)
