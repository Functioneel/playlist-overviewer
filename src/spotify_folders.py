"""Read the user's real Spotify playlist folders (and pinned items) from the
Spotify desktop app's local storage.

Why: the public Spotify Web API does not expose playlist folders — they only
exist in the Spotify desktop client's "Your Library" tree.  The desktop app
caches that tree (the *rootlist*) in a LevelDB database under the user's
local Spotify app data, together with the "pinned" markers.  This module
reads those files directly (stdlib only: a minimal LevelDB table reader plus
a snappy decompressor), so no cookie, token or private API call is needed.

Storage locations (first one that exists is used):

* Windows (standalone):  %LOCALAPPDATA%\\Spotify\\Users\\<id>-user\\primary.ldb
* Windows (MS Store):    %LOCALAPPDATA%\\Packages\\SpotifyAB.SpotifyMusic_*\\LocalState\\Spotify\\Users\\<id>-user\\primary.ldb
* macOS:                 ~/Library/Application Support/Spotify/PersistentCache/Users/<id>-user/primary.ldb
* Linux:                 ~/.cache/spotify/Users/<id>-user/primary.ldb

The rootlist value is a protobuf-like blob of entries:

    spotify:playlist:<id>
    spotify:start-group:<folder id>:<folder name, urlencoded (+ for space)>
    spotify:end-group:<folder id>

Pinned items live under keys ``!col#ylpin#<uri>#`` (uri is
``spotify:folder:<id>`` for a pinned folder or ``spotify:playlist:<id>``).

The desktop app rewrites these files while it runs (a ``.log`` file is
locked); the ``.ldb`` tables are readable even then.  When the app is closed
the freshest data may be in the ``.log``; we try it first and fall back to
the ``.ldb`` tables.
"""

from __future__ import annotations

import glob
import os
import re
import sys
from urllib.parse import unquote_plus

# ---------------------------------------------------------------------------
# candidate storage locations
# ---------------------------------------------------------------------------


def _candidate_roots() -> list[str]:
    """Directories that may contain a ``<user>-user/primary.ldb`` folder."""
    roots: list[str] = []
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            roots.append(os.path.join(local, "Spotify", "Users"))
            roots.extend(glob.glob(os.path.join(
                local, "Packages", "SpotifyAB.SpotifyMusic_*", "LocalState", "Spotify", "Users")))
    elif sys.platform == "darwin":
        roots.append(os.path.expanduser(
            "~/Library/Application Support/Spotify/PersistentCache/Users"))
    else:
        xdg = os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache"))
        roots.append(os.path.join(xdg, "spotify", "Users"))
    return roots


def find_user_dirs() -> list[str]:
    """All ``<user>-user`` directories with a ``primary.ldb`` LevelDB inside."""
    out: list[str] = []
    for root in _candidate_roots():
        if not os.path.isdir(root):
            continue
        for name in os.listdir(root):
            if name.endswith("-user"):
                db = os.path.join(root, name, "primary.ldb")
                if os.path.isdir(db):
                    out.append(db)
    return out


# ---------------------------------------------------------------------------
# minimal LevelDB table reader (only what the rootlist needs)
# ---------------------------------------------------------------------------

def _varint(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        b = data[pos]
        pos += 1
        value |= (b & 0x7F) << shift
        if not b & 0x80:
            return value, pos
        shift += 7


def _snappy_uncompress(data: bytes) -> bytes:
    """Decompress a raw snappy block (as used by LevelDB tables)."""
    size, pos = _varint(data, 0)
    out = bytearray()
    n = len(data)
    while pos < n:
        tag = data[pos]
        pos += 1
        kind = tag & 0x03
        if kind == 0:  # literal
            ln = tag >> 2
            if ln < 60:
                ln += 1
            else:
                extra = ln - 59
                ln = int.from_bytes(data[pos:pos + extra], "little") + 1
                pos += extra
            out += data[pos:pos + ln]
            pos += ln
            continue
        if kind == 1:
            ln = ((tag >> 2) & 0x07) + 4
            off = ((tag >> 5) << 8) | data[pos]
            pos += 1
        elif kind == 2:
            ln = (tag >> 2) + 1
            off = int.from_bytes(data[pos:pos + 2], "little")
            pos += 2
        else:
            ln = (tag >> 2) + 1
            off = int.from_bytes(data[pos:pos + 4], "little")
            pos += 4
        start = len(out) - off
        if start >= 0 and ln <= off:
            out += out[start:start + ln]  # fast path: non-overlapping
        else:
            for i in range(ln):
                out.append(out[start + i])
    if len(out) != size:
        raise ValueError("snappy: length mismatch")
    return bytes(out)


def _read_block(data: bytes, offset: int, size: int) -> bytes:
    raw = data[offset:offset + size]
    ctype = data[offset + size]
    if ctype == 0:
        return raw
    if ctype == 1:
        return _snappy_uncompress(raw)
    raise ValueError(f"unsupported leveldb compression {ctype}")


def _iter_block(block: bytes):
    """Yield ``(key, value)`` pairs of a LevelDB block (prefix-compressed)."""
    num_restarts = int.from_bytes(block[-4:], "little")
    limit = len(block) - (1 + num_restarts) * 4
    pos = 0
    last = b""
    while pos < limit:
        shared, pos = _varint(block, pos)
        unshared, pos = _varint(block, pos)
        vlen, pos = _varint(block, pos)
        key = last[:shared] + block[pos:pos + unshared]
        pos += unshared
        val = block[pos:pos + vlen]
        pos += vlen
        last = key
        yield key, val


_MAGIC = bytes.fromhex("57fb808b247547db")  # LevelDB table magic (little endian)


def read_table(path: str) -> list[tuple[bytes, int, bytes]]:
    """All ``(user_key, sequence, value)`` entries of a LevelDB ``.ldb`` table."""
    with open(path, "rb") as fh:
        data = fh.read()
    if len(data) < 48 or data[-8:] != _MAGIC:
        return []
    # footer: metaindex handle (varint, varint), index handle (varint, varint)
    pos = len(data) - 48
    _, pos = _varint(data, pos)
    _, pos = _varint(data, pos)
    index_off, pos = _varint(data, pos)
    index_size, pos = _varint(data, pos)
    out: list[tuple[bytes, int, bytes]] = []
    for _ikey, handle in _iter_block(_read_block(data, index_off, index_size)):
        off, p = _varint(handle, 0)
        size, _ = _varint(handle, p)
        for k, v in _iter_block(_read_block(data, off, size)):
            # internal key = user key + 8 byte trailer (type byte + 7-byte seq)
            uk, tail = k[:-8], k[-8:]
            vtype = tail[0]
            seq = int.from_bytes(tail[1:], "little")
            if vtype == 1:  # value
                out.append((uk, seq, v))
    return out


# ---------------------------------------------------------------------------
# rootlist parsing
# ---------------------------------------------------------------------------

_ROOTLIST_KEY_RE = re.compile(rb"rootlist")
_PINNED_PREFIX = b"!col#ylpin#"
_ENTRY_URI_RE = re.compile(rb"spotify:(?:playlist|start-group|end-group):[A-Za-z0-9%+_.~:-]+")


def parse_rootlist(blob: bytes) -> list[dict]:
    """Turn the rootlist blob into a nested list of folder/playlist nodes.

    Returns a list of nodes:
      ``{"type": "folder", "id": "...", "name": "...", "children": [...]}``
      ``{"type": "playlist", "id": "..."}``
    """
    uris = [m.group(0).decode("utf-8", "replace") for m in _ENTRY_URI_RE.finditer(blob)]
    root: list[dict] = []
    stack: list[list[dict]] = [root]
    for uri in uris:
        body = uri[len("spotify:"):]
        if body.startswith("playlist:"):
            stack[-1].append({"type": "playlist", "id": body.split(":", 1)[1]})
        elif body.startswith("start-group:"):
            rest = body[len("start-group:"):]
            fid, _, raw_name = rest.partition(":")
            node = {"type": "folder", "id": fid,
                    "name": unquote_plus(raw_name) if raw_name else fid,
                    "children": []}
            stack[-1].append(node)
            stack.append(node["children"])
        elif body.startswith("end-group:"):
            if len(stack) > 1:
                stack.pop()
    return root


def _pinned_from_keys(keys: list[bytes]) -> list[str]:
    """Pinned library URIs from the ``!col#ylpin#<len><uri>#`` keys.

    The URI is prefixed by its varint length byte (e.g. ``\x1f`` for a
    31-byte ``spotify:folder:<16 hex>`` URI).
    """
    out: list[str] = []
    for k in keys:
        if not k.startswith(_PINNED_PREFIX):
            continue
        rest = k[len(_PINNED_PREFIX):].rstrip(b"#")
        # drop the varint length prefix (1..2 bytes) up to "spotify:"
        i = rest.find(b"spotify:")
        if i < 0:
            continue
        rest = rest[i:]
        if rest:
            out.append(rest.decode("utf-8", "replace"))
    return out


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def _read_db(db_dir: str) -> tuple[bytes | None, str, list[bytes]]:
    """Read the newest rootlist blob and the pinned keys from a LevelDB dir.

    Returns ``(rootlist blob or None, user id, pinned uris)``.
    """
    user_id = os.path.basename(os.path.dirname(db_dir)).removesuffix("-user")
    files = sorted(glob.glob(os.path.join(db_dir, "*")),
                   key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0,
                   reverse=True)
    best_seq = -1
    best_blob: bytes | None = None
    pinned_keys: list[bytes] = []

    def scan(entries):
        nonlocal best_seq, best_blob
        for user_key, seq, value in entries:
            if user_key.startswith(_PINNED_PREFIX):
                pinned_keys.append(user_key)
                continue
            # the rootlist blob key looks like: !pl#slc#/spotify:user:<id>:rootlist#
            if b"rootlist" in user_key and value and (b"playlist" in value or b"group" in value):
                if seq > best_seq:
                    best_seq = seq
                    best_blob = value

    for path in files:
        try:
            if path.endswith(".log"):
                for batch in _iter_log(path):
                    scan(batch)
            elif path.endswith(".ldb"):
                scan(read_table(path))
        except (OSError, ValueError, IndexError):
            continue  # locked or unreadable file: skip, the other tables have it

    pinned = []
    seen = set()
    for uri in _pinned_from_keys(pinned_keys):
        if uri not in seen:
            seen.add(uri)
            pinned.append(uri)
    return best_blob, user_id, pinned


def _iter_log(path: str):
    """Yield ``(key, seq, value)`` from a LevelDB ``.log`` (write batch log)."""
    with open(path, "rb") as fh:
        data = fh.read()
    full, first, middle, last = 1, 2, 3, 4
    pos = 0
    n = len(data)
    buf = b""
    while pos + 7 <= n:
        length = int.from_bytes(data[pos + 4:pos + 6], "little")
        rtype = data[pos + 6]
        frag = data[pos + 7:pos + 7 + length]
        pos += 7 + length
        if rtype == full:
            for item in _iter_batch(frag):
                yield item
            buf = b""
        elif rtype == first:
            buf = frag
        elif rtype == middle:
            buf += frag
        elif rtype == last:
            buf += frag
            for item in _iter_batch(buf):
                yield item
            buf = b""


def _iter_batch(buf: bytes):
    if len(buf) < 12:
        return
    seq = int.from_bytes(buf[:8], "little")
    count = int.from_bytes(buf[8:12], "little")
    pos = 12
    try:
        for _ in range(count):
            vtype = buf[pos]
            pos += 1
            klen, pos = _varint(buf, pos)
            key = buf[pos:pos + klen]
            pos += klen
            if vtype == 1:  # put
                vlen, pos = _varint(buf, pos)
                val = buf[pos:pos + vlen]
                pos += vlen
                yield key, seq, val
            # vtype 0 = delete: ignore
    except IndexError:
        return


def load_folders(db_dir: str | None = None) -> dict:
    """Read the Spotify desktop folder tree.

    Returns::

        {"ok": True, "user": "<spotify user id>", "source": "<db dir>",
         "tree": [nodes...],       # nested folders/playlists in sidebar order
         "pinned": ["spotify:folder:<id>", "spotify:playlist:<id>", ...],
         "updated": <db dir mtime>}

    When nothing is found, returns ``{"ok": False, "error": "...", ...}``.
    """
    dirs = [db_dir] if db_dir else find_user_dirs()
    if not dirs:
        return {"ok": False, "error": "No Spotify desktop app storage found on this machine",
                "tree": [], "pinned": [], "user": "", "source": ""}
    # newest account directory first
    dirs = sorted(dirs, key=lambda d: os.path.getmtime(d) if os.path.exists(d) else 0,
                  reverse=True)
    for d in dirs:
        try:
            blob, user_id, pinned = _read_db(d)
        except OSError:
            continue
        if blob is None:
            continue
        tree = parse_rootlist(blob)
        return {
            "ok": True,
            "user": user_id,
            "source": d,
            "tree": tree,
            "pinned": pinned,
            "updated": os.path.getmtime(d),
            "error": "",
        }
    return {"ok": False,
            "error": "Spotify desktop folder data not found (open the Spotify desktop app once so it caches the library)",
            "tree": [], "pinned": [], "user": "", "source": ""}


def summarize(folders: dict) -> str:
    """Short human summary, e.g. ``3 folders, 12 playlists, 1 pinned``."""
    tree = folders.get("tree") or []
    n_folders = n_playlists = 0

    def walk(nodes):
        nonlocal n_folders, n_playlists
        for n in nodes:
            if n.get("type") == "folder":
                n_folders += 1
                walk(n.get("children") or [])
            else:
                n_playlists += 1

    walk(tree)
    pinned = folders.get("pinned") or []
    return f"{n_folders} folder(s), {n_playlists} playlist(s), {len(pinned)} pinned"


if __name__ == "__main__":  # quick manual check: python src/spotify_folders.py
    import json
    data = load_folders()
    print(json.dumps({k: v for k, v in data.items() if k != "tree"}, indent=2, ensure_ascii=False))
    print(summarize(data))
    for node in data.get("tree") or []:
        print(node.get("type"), node.get("name") or node.get("id"))
