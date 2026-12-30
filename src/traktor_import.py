"""Import files that were downloaded for a missing Spotify track into Traktor.

Traktor keeps its whole library in one XML file, ``collection.nml``:

* ``<COLLECTION>`` — one ``<ENTRY>`` per file in the collection.  Its
  ``<LOCATION DIR=... FILE=... VOLUME=...>`` defines the *primary key*:
  ``VOLUME + DIR + FILE`` (e.g. ``X:/:Music/:Sets/:Artist - Title.aiff``).
* ``<PLAYLISTS>`` — a tree of ``<NODE TYPE="FOLDER">`` / ``<NODE TYPE="PLAYLIST">``.
  A playlist has a ``<PLAYLIST UUID=... ENTRIES=n TYPE="LIST">`` whose
  ``<ENTRY><PRIMARYKEY TYPE="TRACK" KEY=.../></ENTRY>`` items reference the
  collection entries by that primary key.

This module edits the file *by hand* (surgical text edits) instead of
re-serialising the XML through ElementTree: that keeps every attribute, the
attribute order and the file's layout byte-for-byte intact, which matters for
a live DJ library.  Traktor itself must be closed while the file is written —
it rewrites the whole file on exit and would overwrite anything written while
it is open.
"""

from __future__ import annotations

import os
import re
import shutil
import time
import uuid
import xml.etree.ElementTree as ET

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

_XML_ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}


def xml_escape(value: str) -> str:
    return "".join(_XML_ENTITIES.get(ch, ch) for ch in str(value))


def xml_unescape(value: str) -> str:
    return (str(value).replace("&lt;", "<").replace("&gt;", ">")
            .replace("&quot;", '"').replace("&apos;", "'").replace("&amp;", "&"))


def location_from_path(path: str) -> tuple[str, str, str]:
    """(VOLUME, DIR, FILE) as Traktor stores them for a real file path.

    ``X:/Music/foo/Bar.aiff`` -> (``X:``, ``/:Music/:foo/:``, ``Bar.aiff``).
    """
    p = os.path.abspath(path)
    drive, rest = os.path.splitdrive(p)
    rest = rest.replace("\\", "/")
    if not rest.startswith("/"):
        rest = "/" + rest
    parts = [x for x in rest.split("/") if x]
    filename = parts[-1] if parts else ""
    dir_raw = "/:" + "".join(d + "/:" for d in parts[:-1]) if len(parts) > 1 else "/:"
    volume = drive.upper() if drive and drive.endswith(":") else drive
    return volume, dir_raw, filename


def primary_key(path: str) -> str:
    vol, dir_raw, filename = location_from_path(path)
    return f"{vol}{dir_raw}{filename}"


_ATTR_RE = re.compile(r'(\w+)\s*=\s*"([^"]*)"')


def _attrs(tag: str) -> dict[str, str]:
    return {k: xml_unescape(v) for k, v in _ATTR_RE.findall(tag)}


# ---------------------------------------------------------------------------
# parsing the parts of the NML we need (tolerant, structure-aware)
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"<(/?)([A-Za-z_][\w.-]*)([^>]*?)(/?)>")
_ENTRY_RE = re.compile(r"<ENTRY\b([^>]*)>(.*?)</ENTRY>", re.S)
_LOCATION_RE = re.compile(r"<LOCATION\b([^>]*)/?>")
_COLLECTION_RE = re.compile(r"<COLLECTION\b[^>]*>")
_COLLECTION_END_RE = re.compile(r"</COLLECTION>")
_PLAYLISTS_RE = re.compile(r"<PLAYLISTS\b[^>]*>")


def parse_collection(text: str) -> dict[str, dict]:
    """key -> {"title", "artist", "volume", "dir", "file"} per collection entry."""
    out: dict[str, dict] = {}
    cm = _COLLECTION_RE.search(text)
    if cm is None:
        return out
    cend = _COLLECTION_END_RE.search(text, cm.end())
    if cend is None:
        return out
    chunk = text[cm.end():cend.start()]
    for m in _ENTRY_RE.finditer(chunk):
        body = m.group(2)
        loc = _LOCATION_RE.search(body)
        if loc is None:
            continue
        la = _attrs(loc.group(1))
        volume, dir_raw, filename = la.get("VOLUME", ""), la.get("DIR", ""), la.get("FILE", "")
        key = f"{volume}{dir_raw}{filename}"
        ea = _attrs(m.group(1))
        out[key] = {"title": ea.get("TITLE", ""), "artist": ea.get("ARTIST", ""),
                    "volume": volume, "dir": dir_raw, "file": filename}
    return out


def parse_playlists(text: str) -> list[dict]:
    """All ``NODE TYPE="PLAYLIST"`` elements in document order.

    Each item: ``{"name", "folder" (list), "display", "node_start",
    "node_end", "uuid", "entries"}``.  ``node_end`` is the offset just after
    the matching ``</NODE>`` (the full element *including* its SUBNODES).
    """
    out: list[dict] = []
    pm = _PLAYLISTS_RE.search(text)
    if pm is None:
        return out
    stack: list[dict] = []
    for m in _TOKEN_RE.finditer(text, pm.end()):
        closing, tag, attr_text, selfclose = m.group(1), m.group(2), m.group(3), m.group(4)
        if tag == "NODE":
            if closing:
                if stack:
                    frame = stack.pop()
                    # closing offset of a node = end of the whole node element
                    if frame.get("node") is not None:
                        frame["node"]["node_end"] = m.end()
                        if stack and stack[-1].get("node") is not None:
                            stack[-1]["node"]["node_end"] = m.end()
                continue
            attrs = _attrs(attr_text)
            frame = {"node": None, "folder": list(stack[-1]["folder"]) if stack else []}
            ntype = attrs.get("TYPE", "")
            name = attrs.get("NAME", "")
            if ntype == "PLAYLIST":
                node = {"name": name, "folder": list(frame["folder"]),
                        "node_start": m.start(), "node_end": None,
                        "uuid": "", "entries": ""}
                frame["node"] = node
                out.append(node)
            elif ntype == "FOLDER" and name and name != "$ROOT":
                frame["folder"] = frame["folder"] + [name]
            if selfclose:
                if frame.get("node") is not None:
                    frame["node"]["node_end"] = m.end()
            else:
                stack.append(frame)
        elif tag == "PLAYLIST" and stack and not closing and stack[-1].get("node") is not None:
            pa = _attrs(attr_text)
            stack[-1]["node"]["uuid"] = pa.get("UUID", "")
            stack[-1]["node"]["entries"] = pa.get("ENTRIES", "")
        elif tag == "PLAYLISTS" and closing:
            break
    for node in out:
        node["display"] = " / ".join(node["folder"] + [node["name"]])
    return out


def playlist_keys(text: str, node: dict) -> list[str]:
    """The PRIMARYKEY keys inside a playlist node."""
    seg = text[node["node_start"]:node["node_end"]]
    return [xml_unescape(k) for k in re.findall(r'<PRIMARYKEY\b[^>]*\bKEY="([^"]*)"', seg)]


def find_playlist(text: str, display: str) -> dict | None:
    """Find a playlist node by display path ("Folder / Sub / Name")."""
    for node in parse_playlists(text):
        if node["display"] == display:
            return node
    cands = [node for node in parse_playlists(text) if node["name"] == display]
    if len(cands) == 1:
        return cands[0]
    return None


# ---------------------------------------------------------------------------
# editing the text
# ---------------------------------------------------------------------------

def _new_uuid() -> str:
    return uuid.uuid4().hex


def guess_artist_title(filename: str, track: dict | None = None) -> tuple[str, str]:
    """Guess (artist, title) for a new collection entry from the file name.

    ``"Artist - Title.aiff"`` is the usual downloader naming.  When the
    Spotify track is known its title/artist are used directly (that is what
    the comparison matches against), so a file called ``14 - Power.flac``
    gets the real artist instead of the track number.
    """
    stem = os.path.splitext(filename)[0].replace("_", " ").strip()
    if track:
        title = (track.get("title") or "").strip()
        artist = (track.get("artist") or "").strip()
        if title:
            # Spotify's artist list ("Netsky, Urbandawn"): keep the first
            # artist for the entry, like Traktor does
            if artist and "," in artist:
                artist = artist.split(",", 1)[0].strip()
            if not artist:
                # fall back to the "Artist - Title" file name
                if " - " in stem:
                    left, right = (p.strip() for p in stem.split(" - ", 1))
                    from match import title_key
                    if title_key(right) == title_key(title):
                        artist = left
            return artist, title
    if " - " not in stem:
        return "", stem
    left, right = (p.strip() for p in stem.split(" - ", 1))
    return left, right


def _new_file_entry(path: str, track: dict | None = None) -> str:
    """A minimal Traktor <ENTRY> for a newly added file (no analysis data)."""
    vol, dir_raw, filename = location_from_path(path)
    artist, title = guess_artist_title(filename, track)
    now = time.localtime()
    stamp = f"{now.tm_year}/{now.tm_mon}/{now.tm_mday}"
    return (
        f'<ENTRY MODIFIED_DATE="{stamp}" '
        f'MODIFIED_TIME="{now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec}" '
        f'TITLE="{xml_escape(title)}" ARTIST="{xml_escape(artist)}">'
        f'<LOCATION DIR="{xml_escape(dir_raw)}" FILE="{xml_escape(filename)}" '
        f'VOLUME="{xml_escape(vol)}"></LOCATION>'
        f'<MODIFICATION_INFO AUTHOR_TYPE="user"></MODIFICATION_INFO>'
        f'<INFO BITRATE="0" PLAYTIME="0" PLAYTIME_FLOAT="0.000000" '
        f'IMPORT_DATE="{stamp}" FILESIZE="0"></INFO>'
        f'</ENTRY>\n'
    )


def _playlist_add_keys(text: str, node: dict, keys: list[str]) -> str:
    """Append PRIMARYKEY entries to the PLAYLIST element of *node*.

    Returns the new text (offsets are recomputed on each call, so callers
    re-find the node after every edit).
    """
    if not keys:
        return text
    start, end = node["node_start"], node["node_end"]
    seg = text[start:end]
    pm = re.search(r"<PLAYLIST\b[^>]*>", seg)
    if pm is None:
        # a playlist node without an explicit PLAYLIST element (rare)
        pl_xml = (f'<PLAYLIST ENTRIES="{len(keys)}" TYPE="LIST" UUID="{_new_uuid()}">'
                  + "".join(f'<ENTRY><PRIMARYKEY TYPE="TRACK" KEY="{xml_escape(k)}"></PRIMARYKEY>\n</ENTRY>\n'
                            for k in keys)
                  + '</PLAYLIST>')
        return text[:end] + pl_xml + text[end:]
    pl_tag = pm.group(0)
    pa = _attrs(pl_tag)
    try:
        count = int(pa.get("ENTRIES", "0") or 0) + len(keys)
    except ValueError:
        count = seg.count("<ENTRY") + len(keys)
    new_tag = re.sub(r'(ENTRIES=")\d+(")', lambda mm: f"{mm.group(1)}{count}{mm.group(2)}", pl_tag, count=1)
    if new_tag == pl_tag and 'ENTRIES="' not in pl_tag:
        new_tag = pl_tag[:-1] + f' ENTRIES="{count}">'
    close_rel = seg.find("</PLAYLIST>", pm.end())
    if close_rel < 0:
        raise ValueError("malformed playlist in collection.nml")
    entries_xml = "".join(
        f'<ENTRY><PRIMARYKEY TYPE="TRACK" KEY="{xml_escape(k)}"></PRIMARYKEY>\n</ENTRY>\n'
        for k in keys)
    seg = seg[:pm.start()] + new_tag + seg[pm.end():close_rel] + entries_xml + seg[close_rel:]
    return text[:start] + seg + text[end:]


def _collection_add_entries(text: str, entries_xml: list[str]) -> str:
    """Insert new ENTRY elements into <COLLECTION> and bump its ENTRIES count."""
    cm = _COLLECTION_RE.search(text)
    if cm is None:
        raise ValueError("collection.nml has no COLLECTION section")
    cend = _COLLECTION_END_RE.search(text, cm.end())
    if cend is None:
        raise ValueError("collection.nml has no </COLLECTION>")
    insert_at = cend.start()
    new = text[:insert_at] + "".join(entries_xml) + text[insert_at:]
    cm = _COLLECTION_RE.search(new)
    tag = cm.group(0)
    try:
        count = int(_attrs(tag).get("ENTRIES", "0") or 0) + len(entries_xml)
        new_tag = re.sub(r'(ENTRIES=")\d+(")', lambda mm: f"{mm.group(1)}{count}{mm.group(2)}", tag, count=1)
    except ValueError:
        new_tag = tag
    return new[:cm.start()] + new_tag + new[cm.end():]


# ---------------------------------------------------------------------------
# high level API
# ---------------------------------------------------------------------------

def _plan(text: str, playlist_display: str, files: list[str],
          track: dict | None = None) -> dict:
    node = find_playlist(text, playlist_display)
    result: dict = {"added": [], "present_in_collection": [], "already_in_playlist": [],
                    "metadata_to_fix": [], "missing_files": [], "playlist": None, "error": "",
                    "added_count": 0, "added_to_playlist_count": 0, "backup": ""}
    if node is None:
        result["error"] = f"Traktor playlist not found: {playlist_display}"
        return result
    result["playlist"] = {"display": node["display"], "name": node["name"],
                          "folder": node["folder"], "uuid": node["uuid"]}
    keys = set(playlist_keys(text, node))
    coll = parse_collection(text)
    seen: set[str] = set()
    for f in files:
        if not f or not os.path.isfile(f):
            result["missing_files"].append(f)
            continue
        key = primary_key(f)
        if key in seen:
            continue
        seen.add(key)
        if key in keys:
            result["already_in_playlist"].append({"path": f, "key": key})
        elif key in coll:
            result["present_in_collection"].append({"path": f, "key": key})
        else:
            result["added"].append({"path": f, "key": key})
        # would the collection entry's TITLE/ARTIST be corrected by the import?
        if track and key in coll and _entry_metadata_differs(coll[key], track):
            result["metadata_to_fix"].append({"path": f, "key": key,
                                              "title": coll[key]["title"],
                                              "artist": coll[key]["artist"]})
    return result


def _entry_metadata_differs(have: dict, track: dict | None) -> bool:
    """Does the stored TITLE/ARTIST differ from the Spotify track?"""
    if not track or not (track.get("title") or "").strip():
        return False
    title = (track.get("title") or "").strip()
    artist = (track.get("artist") or "").strip()
    if artist and "," in artist:
        artist = artist.split(",", 1)[0].strip()
    if xml_unescape(have.get("title") or "") != title:
        return True
    if artist and xml_unescape(have.get("artist") or "") != artist:
        return True
    return False


def plan_import(nml_path: str, playlist_display: str, files: list[str],
                track: dict | None = None) -> dict:
    """Work out what importing *files* into the Traktor playlist would do.

    Returns ``{"added": [...], "present_in_collection": [...],
    "already_in_playlist": [...], "missing_files": [...], "playlist": ...}``.
    Nothing is written.
    """
    if not nml_path or not os.path.isfile(nml_path):
        return {"added": [], "present_in_collection": [], "already_in_playlist": [],
                "missing_files": [], "playlist": None,
                "error": "collection.nml not found"}
    with open(nml_path, "r", encoding="utf-8", newline="") as fh:
        text = fh.read()
    return _plan(text, playlist_display, files, track)


def _fix_entry_metadata(text: str, key: str, track: dict | None) -> tuple[str, bool]:
    """Correct TITLE/ARTIST of an existing collection entry from the Spotify track.

    Only the two attributes inside that one ``<ENTRY ...>`` open tag are
    rewritten (rest of the entry and the file are left alone).  Returns
    (text, changed).
    """
    if not track or not (track.get("title") or "").strip():
        return text, False
    title = (track.get("title") or "").strip()
    artist = (track.get("artist") or "").strip()
    if artist and "," in artist:
        artist = artist.split(",", 1)[0].strip()
    cur = parse_collection(text)
    have = cur.get(key)
    if have is None:
        return text, False
    cm = re.search(r"<COLLECTION\b[^>]*>", text)
    ce = text.find("</COLLECTION>", cm.end()) if cm else -1
    if cm is None or ce < 0:
        return text, False
    file_attr = f'FILE="{xml_escape(have["file"])}"'
    dir_attr = f'DIR="{xml_escape(have["dir"])}"'
    for m in re.finditer(r"<ENTRY\b([^>]*)>((?:(?!</ENTRY>).)*)</ENTRY>", text[cm.end():ce], re.S):
        body = m.group(2)
        if file_attr not in body or dir_attr not in body:
            continue
        open_tag = m.group(1)
        new_open = open_tag
        for attr, want in (("TITLE", title), ("ARTIST", artist)):
            if not want:
                continue
            mm = re.search(attr + r'="([^"]*)"', new_open)
            if mm is None:
                new_open = new_open + f' {attr}="{xml_escape(want)}"'
            elif xml_unescape(mm.group(1)) != want:
                new_open = new_open[:mm.start(1)] + xml_escape(want) + new_open[mm.end(1):]
        if new_open == open_tag:
            return text, False
        a = cm.end() + m.start(1)
        b = cm.end() + m.end(1)
        return text[:a] + new_open + text[b:], True
    return text, False


def import_files(nml_path: str, playlist_display: str, files: list[str],
                 backup: bool = True, track: dict | None = None) -> dict:
    """Add *files* to the Traktor playlist ``playlist_display`` in collection.nml.

    * files not yet in the collection get a new collection ``<ENTRY>``;
    * files already in the collection are only added to the playlist (and a
      collection entry whose TITLE/ARTIST do not match the Spotify track yet
      — e.g. a track number saved as the artist by an older version — is
      corrected from the track);
    * files already in the playlist are skipped (never duplicated).

    ``track`` (the Spotify track's ``{"title", "artist"}``) names a new
    collection entry and corrects an existing one when it differs.
    One backup (``collection.nml.bak-<timestamp>``) is written beside the file
    before it is changed.  Returns the plan (+ ``backup`` path and counts).
    """
    if not nml_path or not os.path.isfile(nml_path):
        raise ValueError("collection.nml not found")
    with open(nml_path, "r", encoding="utf-8", newline="") as fh:
        text = fh.read()
    plan = _plan(text, playlist_display, files, track)
    if plan["error"]:
        return plan
    to_add_keys = [i["key"] for i in plan["present_in_collection"]] + [i["key"] for i in plan["added"]]
    fix_keys = [i["key"] for i in plan["already_in_playlist"]] + [i["key"] for i in plan["present_in_collection"]]
    new_text = text
    fixed = 0
    for k in fix_keys:
        new_text, ch = _fix_entry_metadata(new_text, k, track)
        fixed += 1 if ch else 0
    plan["fixed_metadata"] = fixed
    if not to_add_keys and not fixed:
        return plan
    if plan["added"]:
        entries = [_new_file_entry(i["path"], track) for i in plan["added"]]
        new_text = _collection_add_entries(new_text, entries)
    if to_add_keys:
        node = find_playlist(new_text, playlist_display)
        new_text = _playlist_add_keys(new_text, node, to_add_keys)

    backup_path = _write_nml(nml_path, new_text, backup)
    plan["backup"] = backup_path
    plan["added_count"] = len(plan["added"])
    plan["added_to_playlist_count"] = len(to_add_keys)
    return plan


def _write_nml(nml_path: str, new_text: str, backup: bool) -> str:
    """Validate *new_text* as XML, back the file up and write it atomically."""
    ET.fromstring(new_text.encode("utf-8"))     # never write broken XML
    backup_path = ""
    if backup:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup_path = f"{nml_path}.bak-{stamp}"
        n = 1
        while os.path.exists(backup_path):
            backup_path = f"{nml_path}.bak-{stamp}-{n}"
            n += 1
        shutil.copy2(nml_path, backup_path)
    tmp = nml_path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(new_text)
    os.replace(tmp, nml_path)
    return backup_path


def import_many(nml_path: str, playlist_display: str,
                pairs: list[tuple[str, dict | None]],
                backup: bool = True) -> dict:
    """Add/fix several tracks in one edit of collection.nml (one backup).

    ``pairs`` is ``[(file_path, {"title", "artist"}), ...]`` (a pair's track
    may be None when unknown).  For each pair: add it to the playlist (new
    collection entry when the file is not in the collection) and correct the
    collection entry's TITLE/ARTIST when they differ from the track.  The
    whole batch is applied to one text copy, validated, then written once —
    so a failure part-way leaves the file untouched.
    """
    if not nml_path or not os.path.isfile(nml_path):
        raise ValueError("collection.nml not found")
    with open(nml_path, "r", encoding="utf-8", newline="") as fh:
        text = fh.read()
    if find_playlist(text, playlist_display) is None:
        return {"error": f"Traktor playlist not found: {playlist_display}"}
    new_text = text
    added = 0          # new collection entries
    added_keys: list[str] = []   # primary keys appended to the playlist
    fixed = 0
    seen: set[str] = set()
    for path, track in pairs:
        if not path or not os.path.isfile(path):
            continue
        key = primary_key(path)
        if key in seen:
            continue
        seen.add(key)
        node = find_playlist(new_text, playlist_display)
        in_playlist = key in set(playlist_keys(new_text, node))
        coll = parse_collection(new_text)
        if key not in coll:
            new_text = _collection_add_entries(new_text, [_new_file_entry(path, track)])
            added += 1
        else:
            have = coll[key]
            new_text, ch = _fix_entry_metadata(new_text, key, track)
            fixed += 1 if ch else 0
        if not in_playlist and key not in added_keys:
            added_keys.append(key)
    if not added_keys and not fixed:
        return {"error": "", "added_count": 0, "added_to_playlist_count": 0,
                "fixed_metadata": 0, "backup": ""}
    node = find_playlist(new_text, playlist_display)
    new_text = _playlist_add_keys(new_text, node, added_keys)
    backup_path = _write_nml(nml_path, new_text, backup)
    return {"error": "", "added_count": added, "added_to_playlist_count": len(added_keys),
            "fixed_metadata": fixed, "backup": backup_path}
