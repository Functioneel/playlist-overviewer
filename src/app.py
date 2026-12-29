"""Playlist Overviewer - core: config, data loading, linking, comparison.

Spotify side: the Spotify Web API (Authorization Code + PKCE), see
``spotify.py``.  Traktor side: ``collection.nml``.

Data model
----------
config.json::

    {
      "port": 5173,
      "traktor_nml": "X:/Users/<user>/Documents/Native Instruments/Traktor/collection.nml",
      "spotify_client_id": "…",
      "playlists": [
        {"name": "Example",
         "spotify": {"id": "abcdefghijklmnopqrstuv", "name": "Example"},
         "traktor": "Folder / Subfolder / Playlist"}
      ]
    }

``spotify`` identifies the Spotify playlist by its id; ``name`` is just a
cached display label (refreshed from the API).  ``traktor`` is the display
path of the Traktor playlist (``folder / name``).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

from match import build_title_index, match_tracks
from parse import (
    SpotifyPlaylist,
    SpotifyTrack,
    TraktorLibrary,
    TraktorPlaylist,
    TraktorTrack,
    parse_json,
    parse_m3u,
    parse_nml,
    parse_spotify_csv,
    parse_txt,
)
from spotify import (
    SpotifyAuth,
    SpotifyClient,
    SpotifyError,
    SpotifyPlaylist as ApiPlaylist,
    cache_file_for,
)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_CONFIG = os.path.join(ROOT, "config.json")
TOKEN_PATH = os.path.join(ROOT, "cache", "spotify", "token.json")
CACHE_DIR = os.path.join(ROOT, "cache", "spotify")

TRACK_EXTENSIONS = {
    ".mp3", ".aiff", ".aif", ".flac", ".wav", ".m4a", ".mp4", ".ogg", ".opus", ".wma",
}


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

def default_config() -> dict:
    """Default config; guesses the collection.nml location on Windows."""
    nml = ""
    home = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    ni = os.path.join(home, "Documents", "Native Instruments")
    if os.path.isdir(ni):
        for name in sorted(os.listdir(ni), reverse=True):
            cand = os.path.join(ni, name, "collection.nml")
            if os.path.isfile(cand):
                nml = cand
                break
    return {
        "port": 5173,
        "traktor_nml": nml.replace("\\", "/"),
        "spotify_client_id": os.environ.get("SPOTIFY_CLIENT_ID", ""),
        "playlists": [],
    }


def load_config(path: str = DEFAULT_CONFIG) -> dict:
    cfg = default_config()
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    if isinstance(cfg.get("traktor_nml"), str):
        cfg["traktor_nml"] = cfg["traktor_nml"].replace("\\", "/")
    # env var wins when set (never store the client id in the repo if you use it)
    if os.environ.get("SPOTIFY_CLIENT_ID"):
        cfg["spotify_client_id"] = os.environ["SPOTIFY_CLIENT_ID"]
    return cfg


def save_config(cfg: dict, path: str = DEFAULT_CONFIG) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# URL / id parsing
# ---------------------------------------------------------------------------

_SPOTIFY_URL = re.compile(r"(?:spotify:playlist:([A-Za-z0-9]+))|(?:open\.spotify\.com/(?:intl-[a-z-]+/)?playlist/([A-Za-z0-9]+))")
_PLAYLIST_ID = re.compile(r"^[A-Za-z0-9]{1,64}$")


def parse_playlist_id(text: str) -> str:
    """Accept a playlist URL, a spotify: URI or a bare playlist id."""
    text = (text or "").strip()
    m = _SPOTIFY_URL.search(text)
    if m:
        return m.group(1) or m.group(2) or ""
    if _PLAYLIST_ID.match(text):
        return text
    return ""


# ---------------------------------------------------------------------------
# non-API file sources (kept for plain track lists next to the API)
# ---------------------------------------------------------------------------

def load_spotify_source(path: str) -> list[SpotifyPlaylist]:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".csv":
        return parse_spotify_csv(path)
    if ext in (".m3u", ".m3u8"):
        return [parse_m3u(path)]
    if ext == ".json":
        return parse_json(path)
    if ext in (".txt",):
        return [parse_txt(path)]
    try:
        return parse_spotify_csv(path)
    except Exception:
        return [parse_txt(path)]


def is_track_file(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in TRACK_EXTENSIONS


# ---------------------------------------------------------------------------
# runtime state
# ---------------------------------------------------------------------------

@dataclass
class LibraryState:
    traktor_path: str = ""
    traktor_mtime: float = 0.0
    library: TraktorLibrary | None = None
    traktor_error: str = ""

    # link index -> (SpotifyError message) for the last load attempt
    spotify_errors: dict[str, str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self.spotify_errors = self.spotify_errors if self.spotify_errors is not None else {}


class App:
    def __init__(self, config_path: str = DEFAULT_CONFIG, port: int | None = None):
        self.config_path = config_path
        self.cfg = load_config(config_path)
        # the port actually being served (wins over config "port" when set)
        self.bound_port = int(port) if port else int(self.cfg.get("port") or 5173)
        self.state = LibraryState()
        self._lock = threading.RLock()
        self.spotify_auth = SpotifyAuth(TOKEN_PATH, self.cfg.get("spotify_client_id", ""))
        self.spotify = SpotifyClient(self.spotify_auth, CACHE_DIR)

    # -- config ------------------------------------------------------------
    def reload_config(self) -> None:
        self.cfg = load_config(self.config_path)
        self.spotify_auth.client_id = self.cfg.get("spotify_client_id", "")

    def update_config(self, patch: dict) -> dict:
        with self._lock:
            for key in ("traktor_nml", "spotify_client_id", "playlists", "port"):
                if key in patch:
                    self.cfg[key] = patch[key]
            if isinstance(self.cfg.get("traktor_nml"), str):
                self.cfg["traktor_nml"] = self.cfg["traktor_nml"].replace("\\", "/")
            save_config(self.cfg, self.config_path)
            self.spotify_auth.client_id = self.cfg.get("spotify_client_id", "")
        return self.cfg

    # -- traktor -----------------------------------------------------------
    def refresh(self, force: bool = False) -> LibraryState:
        """Load collection.nml, re-reading it when the file changed."""
        with self._lock:
            st = self.state
            nml = self.cfg.get("traktor_nml", "")
            try:
                mtime = os.path.getmtime(nml) if nml and os.path.exists(nml) else 0.0
            except OSError:
                mtime = 0.0
            if force or nml != st.traktor_path or mtime != st.traktor_mtime or st.library is None:
                st.traktor_path = nml
                st.traktor_mtime = mtime
                st.traktor_error = ""
                if nml and os.path.exists(nml):
                    try:
                        st.library = parse_nml(nml, check_files=True)
                    except Exception as exc:  # noqa: BLE001 - surfaced in the UI
                        st.library = TraktorLibrary(collection={})
                        st.traktor_error = f"{type(exc).__name__}: {exc}"
                else:
                    st.library = TraktorLibrary(collection={})
                    st.traktor_error = f"NML not found: {nml}" if nml else "No NML configured"
            return st

    def _state(self) -> LibraryState:
        return self.refresh()

    # -- spotify api -------------------------------------------------------
    def _from_api(self, api_pl: ApiPlaylist) -> SpotifyPlaylist:
        return SpotifyPlaylist.from_api(
            playlist_id=api_pl.id, name=api_pl.name, owner=api_pl.owner,
            total=api_pl.total, tracks=api_pl.tracks, image=api_pl.image,
            fetched_at=api_pl.fetched_at,
        )

    def spotify_playlist(self, playlist_id: str) -> SpotifyPlaylist | None:
        """Resolve a linked Spotify playlist id to tracks.

        Always reads the API client's cache (filled by the last successful
        fetch); callers refresh via ``/api/spotify/refresh``.
        """
        if not playlist_id:
            return None
        try:
            return self._from_api(self.spotify.fetch_playlist(playlist_id, use_cache=True))
        except SpotifyError:
            return None

    def refresh_spotify_playlist(self, playlist_id: str) -> SpotifyPlaylist:
        """Force a fresh API fetch for one playlist (invalidates its cache)."""
        self.spotify.invalidate(playlist_id)
        return self._from_api(self.spotify.fetch_playlist(playlist_id, use_cache=False))

    def link_spotify_id(self, link: dict) -> str:
        sp = link.get("spotify") or {}
        return str(sp.get("id") or "")

    def link_label(self, link: dict) -> str:
        sp = link.get("spotify") or {}
        return str(link.get("name") or sp.get("name") or self.link_spotify_id(link) or "Untitled")

    # -- traktor lookup ----------------------------------------------------
    def traktor_playlist(self, display_path: str) -> TraktorPlaylist | None:
        st = self._state()
        lib = st.library
        if lib is None:
            return None
        for pl in lib.playlists:
            if pl.display == display_path or pl.name == display_path:
                return pl
        return None

    # -- comparison --------------------------------------------------------
    def link_key(self, link: dict) -> str:
        return self.link_spotify_id(link)

    def compare_link(self, link: dict) -> dict[str, Any]:
        """Compare one playlist link and return matched / missing / extra data."""
        st = self._state()
        lib = st.library or TraktorLibrary(collection={})
        sp_id = self.link_spotify_id(link)
        pl_name = str((link.get("spotify") or {}).get("name") or sp_id)
        tr_path = link.get("traktor", "")

        error = ""
        spotify_pl: SpotifyPlaylist | None = None
        if sp_id:
            try:
                spotify_pl = self._from_api(self.spotify.fetch_playlist(sp_id, use_cache=True))
            except SpotifyError as exc:
                error = str(exc)
                spotify_pl = self._playlist_from_cache_safe(sp_id)
                if spotify_pl is not None and not error:
                    error = ""
        else:
            error = "No Spotify playlist linked (use Edit link to pick one)"

        traktor_pl = self.traktor_playlist(tr_path)

        sp_tracks = spotify_pl.tracks if spotify_pl else []
        # candidate library tracks: the linked playlist's entries (if any),
        # otherwise the whole collection.
        if traktor_pl is not None:
            candidates: list[TraktorTrack] = []
            seen: set[str] = set()
            for key in traktor_pl.track_keys:
                tr = lib.collection.get(key)
                if tr is not None and key not in seen:
                    seen.add(key)
                    candidates.append(tr)
        else:
            candidates = list(lib.collection.values())

        index = build_title_index(candidates)
        matches = match_tracks(sp_tracks, index)

        matched_rows = []
        missing_rows = []
        for i, sp in enumerate(sp_tracks):
            m = matches.get(i)
            if m is not None:
                tr = candidates[m.traktor_index]
                matched_rows.append({
                    "index": i + 1,
                    "spotify": {"title": sp.title, "artist": sp.artist, "album": sp.album,
                                "isrc": sp.isrc, "spotify_id": sp.spotify_id,
                                "duration_ms": sp.duration_ms},
                    "traktor": {"title": tr.title, "artist": tr.artist, "path": tr.path,
                                "exists": tr.exists, "key": tr.key},
                    "score": round(m.score, 3),
                    "title_sim": round(m.title_sim, 3),
                    "artist_sim": round(m.artist_sim, 3),
                })
            else:
                missing_rows.append({
                    "index": i + 1,
                    "spotify": {"title": sp.title, "artist": sp.artist, "album": sp.album,
                                "isrc": sp.isrc, "spotify_id": sp.spotify_id,
                                "duration_ms": sp.duration_ms},
                })

        matched_cand_idx = {m.traktor_index for m in matches.values()}
        extra_rows = []
        for j, tr in enumerate(candidates):
            if j not in matched_cand_idx:
                extra_rows.append({"title": tr.title, "artist": tr.artist,
                                   "path": tr.path, "exists": tr.exists, "key": tr.key})

        total = len(sp_tracks)
        matched = len(matched_rows)
        missing = len(missing_rows)
        return {
            "name": link.get("name") or (spotify_pl.name if spotify_pl else "") or pl_name,
            "spotify": {"id": sp_id, "name": spotify_pl.name if spotify_pl else pl_name,
                        "owner": spotify_pl.owner if spotify_pl else "",
                        "image": spotify_pl.image if spotify_pl else "",
                        "exists": spotify_pl is not None, "tracks": total,
                        "error": error},
            "traktor": {"playlist": traktor_pl.display if traktor_pl else tr_path,
                        "exists": traktor_pl is not None,
                        "tracks": len(traktor_pl.track_keys) if traktor_pl else 0},
            "total": total,
            "matched": matched,
            "missing": missing,
            "coverage": round(matched / total * 100, 1) if total else 0.0,
            "missing_pct": round(missing / total * 100, 1) if total else 0.0,
            "extra_count": len(extra_rows),
            "missing_rows": missing_rows,
            "matched_rows": matched_rows,
            "extra_rows": extra_rows,
        }

    def _playlist_from_cache_safe(self, playlist_id: str) -> SpotifyPlaylist | None:
        """Last known tracks for a playlist, ignoring any API error."""
        try:
            api_pl = self.spotify.fetch_playlist(playlist_id, use_cache=True)
            return self._from_api(api_pl)
        except SpotifyError:
            return None

    def overview(self) -> dict[str, Any]:
        self.refresh()
        links = []
        errors = []
        for link in self.cfg.get("playlists") or []:
            try:
                links.append(self.compare_link(link))
            except Exception as exc:  # noqa: BLE001 - keep the overview alive
                errors.append({"link": link, "error": f"{type(exc).__name__}: {exc}"})
        links.sort(key=lambda r: (r["missing"], -r["total"]), reverse=True)
        summary = {
            "playlists": len(links),
            "tracks": sum(r["total"] for r in links),
            "matched": sum(r["matched"] for r in links),
            "missing": sum(r["missing"] for r in links),
        }
        summary["coverage"] = round(summary["matched"] / summary["tracks"] * 100, 1) if summary["tracks"] else 0.0
        return {
            "links": links,
            "summary": summary,
            "errors": errors,
            "sources": self.sources_info(),
        }

    # -- metadata for the pickers / settings --------------------------------
    def sources_info(self) -> dict[str, Any]:
        st = self.refresh()
        lib = st.library or TraktorLibrary(collection={})
        return {
            "traktor_nml": self.cfg.get("traktor_nml", ""),
            "traktor_error": st.traktor_error,
            "traktor_loaded": bool(self.cfg.get("traktor_nml")) and os.path.exists(self.cfg.get("traktor_nml", "")),
            "traktor_mtime": st.traktor_mtime,
            "collection_tracks": len(lib.collection),
            "collection_missing": sum(1 for t in lib.collection.values() if not t.exists),
            "playlists": [
                {"name": pl.name, "folder": pl.folder, "display": pl.display,
                 "tracks": len(pl.track_keys)}
                for pl in sorted(lib.playlists, key=lambda p: p.display.lower())
            ],
            "spotify": self.spotify_auth.status(),
            "spotify_client_id": self.cfg.get("spotify_client_id", ""),
            "redirect_uri": self.redirect_uri(),
        }

    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.bound_port}/callback"

    # -- browse -------------------------------------------------------------
    def browse(self, path: str = "") -> dict[str, Any]:
        """List directories (for the folder pickers)."""
        if not path:
            roots = []
            if os.name == "nt":
                for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                    d = f"{letter}:\\"
                    if os.path.isdir(d):
                        roots.append({"name": d, "path": d})
            else:
                roots = [{"name": "/", "path": "/"}]
            return {"path": "", "dirs": roots, "parent": None}
        path = os.path.abspath(path)
        dirs = []
        try:
            for name in sorted(os.listdir(path), key=str.lower):
                full = os.path.join(path, name)
                if os.path.isdir(full) and not name.startswith("."):
                    dirs.append({"name": name, "path": full})
        except OSError as exc:
            return {"path": path, "dirs": [], "parent": os.path.dirname(path), "error": str(exc)}
        parent = os.path.dirname(path)
        if parent == path or parent == "":
            parent = ""
        return {"path": path, "dirs": dirs, "parent": parent}

    def preview_source(self, path: str) -> dict[str, Any]:
        """Peek at a file: which playlists/tracks does it contain?"""
        try:
            pls = load_spotify_source(path)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {
            "ok": True,
            "path": path,
            "playlists": [{"name": p.name, "tracks": len(p.tracks)} for p in pls],
        }
