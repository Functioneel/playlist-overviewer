"""Parsers for the sources this app reads.

Everything in here is pure: no filesystem access except for the explicit
``file_exists`` helper and no network.  That keeps the matching logic easy to
test against fixtures.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# path helpers
# ---------------------------------------------------------------------------

def resolve_nml_path(volume: str, dir_raw: str, filename: str) -> str:
    """Turn Traktor's VOLUME + DIR + FILE into a real filesystem path.

    Traktor writes DIR like ``/:Users/:user/:Music/:Playlist/:`` where every
    ``/:`` is a collapsed separator.  The volume is normally a drive letter
    (``X:``) but can be a Mac volume name or a UNC share.
    """
    parts = [p for p in dir_raw.replace("/:", "/").split("/") if p]
    rel = "/".join(parts + ([filename] if filename else []))
    vol = volume or ""
    if vol.endswith(":") and len(vol) == 2 and vol[0].isalpha():
        return (vol + "/" + rel).replace("/", "\\")
    if vol.startswith("\\\\"):  # UNC share already includes its root
        return (vol.rstrip("\\") + "\\" + rel.replace("/", "\\"))
    return vol + "/" + rel if vol else rel


def file_exists(path: str) -> bool:
    if not path:
        return False
    try:
        return os.path.exists(path)
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Traktor NML
# ---------------------------------------------------------------------------

@dataclass
class TraktorTrack:
    key: str                      # PRIMARYKEY key: VOLUME + DIR + FILE, raw
    title: str
    artist: str
    path: str
    exists: bool = False
    playtime: float = 0.0


@dataclass
class TraktorPlaylist:
    name: str
    folder: str                   # " / ".join(parent folders) or ""
    track_keys: list[str] = field(default_factory=list)

    @property
    def display(self) -> str:
        return f"{self.folder} / {self.name}" if self.folder else self.name


@dataclass
class TraktorLibrary:
    collection: dict[str, TraktorTrack]   # key -> track
    playlists: list[TraktorPlaylist] = field(default_factory=list)


def parse_nml(path: str, check_files: bool = True) -> TraktorLibrary:
    tree = ET.parse(path)
    root = tree.getroot()

    coll_el = root.find("COLLECTION")
    library = TraktorLibrary(collection={})
    if coll_el is not None:
        for entry in coll_el.findall("ENTRY"):
            loc = entry.find("LOCATION")
            if loc is None:
                continue
            volume = loc.get("VOLUME", "")
            dir_raw = loc.get("DIR", "")
            filename = loc.get("FILE", "")
            key = f"{volume}{dir_raw}{filename}"
            info = entry.find("INFO")
            playtime = 0.0
            if info is not None:
                try:
                    playtime = float(info.get("PLAYTIME", 0) or 0)
                except ValueError:
                    playtime = 0.0
            track = TraktorTrack(
                key=key,
                title=entry.get("TITLE", ""),
                artist=entry.get("ARTIST", ""),
                path=resolve_nml_path(volume, dir_raw, filename),
                exists=file_exists(resolve_nml_path(volume, dir_raw, filename)) if check_files else False,
                playtime=playtime,
            )
            library.collection[key] = track

    pl_root = root.find("PLAYLISTS")
    if pl_root is not None:
        _walk_playlists(pl_root, library, folder_parts=[])

    # de-dupe playlist names so every playlist has a stable, unique id
    seen: dict[str, int] = {}
    for pl in library.playlists:
        base = pl.name
        seen[base] = seen.get(base, 0) + 1
        if seen[base] > 1:
            pl.name = f"{base} ({seen[base]})"
    return library


def _read_playlist(node, library: TraktorLibrary, folder_parts: list[str]) -> None:
    """Add one playlist node to the library (does not recurse)."""
    ntype = node.get("TYPE", "")
    name = node.get("NAME", "")
    if ntype == "PLAYLIST":
        pl_el = node.find("PLAYLIST")
        keys: list[str] = []
        if pl_el is not None:
            for entry in pl_el.findall("ENTRY"):
                pk = entry.find("PRIMARYKEY")
                if pk is not None:
                    keys.append(pk.get("KEY", ""))
        library.playlists.append(
            TraktorPlaylist(name=name, folder=" / ".join(folder_parts), track_keys=keys)
        )
    elif ntype == "SMARTLIST":
        # smartlists have no stored entries; report them as empty
        library.playlists.append(
            TraktorPlaylist(name=name, folder=" / ".join(folder_parts), track_keys=[])
        )


def _walk_playlists(node, library: TraktorLibrary, folder_parts: list[str]) -> None:
    """Walk a SUBNODES element: every NODE is a folder, playlist or smartlist.

    In Traktor's NML a NODE can carry both a PLAYLIST/SMARTLIST element and a
    SUBNODES element (the playlists nested *inside* that folder).  We keep
    each node's own folder path local so siblings never see each other's path.
    """
    for child in node:
        if child.tag != "NODE":
            continue
        ntype = child.get("TYPE", "")
        name = child.get("NAME", "")
        sub = child.find("SUBNODES")
        if ntype == "FOLDER":
            child_parts = folder_parts + ([name] if name and name != "$ROOT" else [])
        else:
            child_parts = folder_parts
            _read_playlist(child, library, folder_parts)
        if sub is not None:
            _walk_playlists(sub, library, child_parts)


# ---------------------------------------------------------------------------
# Spotify CSV exports
# ---------------------------------------------------------------------------

@dataclass
class SpotifyTrack:
    title: str
    artist: str
    album: str = ""
    isrc: str = ""
    spotify_id: str = ""
    duration_ms: int = 0
    image: str = ""


@dataclass
class SpotifyPlaylist:
    name: str
    tracks: list[SpotifyTrack] = field(default_factory=list)
    id: str = ""
    owner: str = ""
    total: int = 0
    image: str = ""
    fetched_at: float = 0.0

    @classmethod
    def from_api(cls, playlist_id: str, name: str, owner: str, total: int,
                 tracks: list[dict], image: str = "", fetched_at: float = 0.0) -> "SpotifyPlaylist":
        """Build from the dicts returned by spotify.SpotifyClient."""
        return cls(
            name=name,
            id=playlist_id,
            owner=owner,
            total=total,
            image=image,
            fetched_at=fetched_at,
            tracks=[
                SpotifyTrack(
                    title=str(t.get("title") or ""),
                    artist=str(t.get("artist") or ""),
                    album=str(t.get("album") or ""),
                    isrc=str(t.get("isrc") or ""),
                    spotify_id=str(t.get("spotify_id") or ""),
                    duration_ms=int(t.get("duration_ms") or 0),
                    image=str(t.get("image") or ""),
                )
                for t in tracks
            ],
        )


def _pick_column(fields: list[str], candidates: list[str]) -> str | None:
    lowered = {f.strip().lower(): f for f in fields}
    for cand in candidates:
        if cand in lowered:
            return lowered[cand]
    for cand in candidates:
        for low, original in lowered.items():
            if cand in low:
                return original
    return None


def _sniff_delimiter(sample: str) -> str:
    lines = [ln for ln in sample.splitlines() if ln.strip()][:25]
    best, best_score = ",", -1.0
    for cand in (",", "\t", ";"):
        widths = []
        try:
            for row in csv.reader(lines, delimiter=cand):
                widths.append(len(row))
        except csv.Error:
            continue
        if not widths:
            continue
        mode = max(set(widths), key=widths.count)
        score = (widths.count(mode) / len(widths)) * mode
        if score > best_score:
            best, best_score = cand, score
    return best


def parse_spotify_csv(path: str) -> list[SpotifyPlaylist]:
    """Parse an Exportify / TuneMyMusic / chosic / basic CSV export.

    Multi-playlist exports (with a playlist column) are split by that column;
    single-playlist files get the file name (without extension) as the name.
    """
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        sample = fh.read(16384)
        fh.seek(0)
        delim = _sniff_delimiter(sample)
        reader = csv.DictReader(fh, delimiter=delim)
        fields = [(f or "").strip() for f in (reader.fieldnames or [])]
        reader.fieldnames = fields  # type: ignore[assignment]
        rows = list(reader)

    if not rows:
        return []

    title_col = _pick_column(fields, ["track name", "trackname", "title", "song", "name", "track"])
    artist_col = _pick_column(fields, ["artist name", "artists", "artist", "artist names", "subtitle"])
    album_col = _pick_column(fields, ["album"])
    isrc_col = _pick_column(fields, ["isrc"])
    id_col = _pick_column(fields, ["spotify id", "spotify - id", "spotify track id", "track id"])
    playlist_col = _pick_column(fields, ["playlist name", "playlist", "context"])
    if not title_col or not artist_col:
        raise ValueError(f"Could not find title/artist columns in {path} (found: {fields})")

    # drop Exportify metadata rows ("Total tracks", "Exported at", ...)
    rows = [r for r in rows if (r.get(title_col) or "").strip()]

    grouped: dict[str, list[SpotifyTrack]] = {}
    default_name = os.path.splitext(os.path.basename(path))[0]
    for r in rows:
        pname = ((r.get(playlist_col) or "").strip() if playlist_col else "")
        pname = pname or default_name
        tr = SpotifyTrack(
            title=(r.get(title_col) or "").strip(),
            artist=(r.get(artist_col) or "").strip(),
            album=(r.get(album_col) or "").strip() if album_col else "",
            isrc=(r.get(isrc_col) or "").strip() if isrc_col else "",
            spotify_id=(r.get(id_col) or "").strip() if id_col else "",
        )
        grouped.setdefault(pname, []).append(tr)

    return [SpotifyPlaylist(name=n, tracks=t) for n, t in grouped.items()]


# ---------------------------------------------------------------------------
# Other track-list formats (txt / m3u / json) so the app is not CSV-only
# ---------------------------------------------------------------------------

def _split_extinf(title: str) -> tuple[str, str]:
    """``"Artist - Title"`` -> (title, artist)."""
    title = title.strip()
    if " - " in title:
        artist, title = title.split(" - ", 1)
    elif "-" in title and not title.startswith("-") and not title.endswith("-"):
        artist, title = title.split("-", 1)
    else:
        artist = ""
    return title.strip(), artist.strip()


def parse_m3u(path: str) -> SpotifyPlaylist:
    name = os.path.splitext(os.path.basename(path))[0]
    tracks: list[SpotifyTrack] = []
    pending: SpotifyTrack | None = None
    with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            if line.startswith("#EXTINF"):
                text = line.split(",", 1)[-1] if "," in line else ""
                title, artist = _split_extinf(text)
                pending = SpotifyTrack(title=title, artist=artist)
                tracks.append(pending)
            elif line.startswith("#"):
                continue
            else:
                if pending is not None:
                    # path line following its EXTINF: nothing more to read
                    pending = None
                    continue
                # plain file path without EXTINF: derive artist/title from filename
                base = os.path.splitext(os.path.basename(line.replace("\\", "/")))[0]
                title, artist = _split_extinf(base)
                tracks.append(SpotifyTrack(title=title, artist=artist))
    return SpotifyPlaylist(name=name, tracks=tracks)


def parse_txt(path: str) -> SpotifyPlaylist:
    name = os.path.splitext(os.path.basename(path))[0]
    tracks: list[SpotifyTrack] = []
    with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "\t" in line:
                parts = line.split("\t")
                artist, title = parts[0].strip(), parts[1].strip()
            elif " - " in line:
                artist, title = line.split(" - ", 1)
            else:
                artist, title = "", line
            tracks.append(SpotifyTrack(title=title.strip(), artist=artist.strip()))
    return SpotifyPlaylist(name=name, tracks=tracks)


def parse_json(path: str) -> list[SpotifyPlaylist]:
    with open(path, "r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    out: list[SpotifyPlaylist] = []
    if isinstance(data, dict) and "tracks" in data:
        pl = SpotifyPlaylist(name=str(data.get("name") or os.path.splitext(os.path.basename(path))[0]))
        for item in data["tracks"]:
            pl.tracks.append(
                SpotifyTrack(
                    title=str(item.get("title") or item.get("name") or ""),
                    artist=str(item.get("artist") or item.get("artists") or ""),
                    album=str(item.get("album") or ""),
                    isrc=str(item.get("isrc") or ""),
                    spotify_id=str(item.get("spotify_id") or item.get("id") or ""),
                )
            )
        out.append(pl)
    elif isinstance(data, list):
        pl = SpotifyPlaylist(name=os.path.splitext(os.path.basename(path))[0])
        for item in data:
            if isinstance(item, str):
                pl.tracks.append(SpotifyTrack(title=item, artist=""))
            else:
                pl.tracks.append(
                    SpotifyTrack(
                        title=str(item.get("title") or item.get("name") or ""),
                        artist=str(item.get("artist") or item.get("artists") or ""),
                    )
                )
        out.append(pl)
    return out
