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
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any

import spotify_folders
import traktor_import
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


def _count_folder_children(nodes: list[dict]) -> int:
    """Set ``count`` (number of playlists, deep) on every folder node."""
    total = 0
    for node in nodes:
        if node.get("type") == "folder":
            node["count"] = _count_folder_children(node.get("children") or [])
            total += node["count"]
        else:
            total += 1
    return total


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
        "sort": {"key": "missing", "dir": "desc"},
        "order": [],
        "missing_height": DEFAULT_MISSING_HEIGHT,
        "command": "",
        "commands": [],
    }


# height (px) of the missing-tracks list on the overview cards (all cards use
# the same height; the user can change it with the drag handle or in Settings)
DEFAULT_MISSING_HEIGHT = 374


def _clamp_missing_height(value: Any) -> int:
    """Coerce a missing-list height to a sensible pixel value."""
    try:
        h = int(round(float(value)))
    except (TypeError, ValueError):
        return DEFAULT_MISSING_HEIGHT
    return max(60, min(4000, h))


def _clean_commands(value: Any) -> list[dict[str, str]]:
    """Normalise the command templates list: [{"name", "command"}, ...]."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    if not isinstance(value, list):
        return out
    for item in value:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        command = str(item.get("command") or "").strip()
        if not name or not command or name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "command": command})
    return out


def first_artist(artist: str, artists: list[str] | None = None) -> str:
    """The first artist of a track.

    ``artists`` is the raw list from the Spotify API (preferred, exact);
    otherwise the ``", "``-joined ``artist`` string is split at the first
    separator.
    """
    if artists:
        for name in artists:
            if str(name).strip():
                return str(name).strip()
    text = (artist or "").strip()
    if not text:
        return ""
    for sep in (", ", " & ", " / ", "; "):
        if sep in text:
            text = text.split(sep, 1)[0]
            break
    return text.strip()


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
            for key in ("traktor_nml", "spotify_client_id", "playlists", "port",
                        "sort", "order", "command"):
                if key in patch:
                    self.cfg[key] = patch[key]
            if "missing_height" in patch:
                self.cfg["missing_height"] = _clamp_missing_height(patch["missing_height"])
            if "commands" in patch:
                self.cfg["commands"] = _clean_commands(patch["commands"])
            if isinstance(self.cfg.get("traktor_nml"), str):
                self.cfg["traktor_nml"] = self.cfg["traktor_nml"].replace("\\", "/")
            if isinstance(self.cfg.get("command"), str):
                self.cfg["command"] = self.cfg["command"].strip()
            save_config(self.cfg, self.config_path)
            self.spotify_auth.client_id = self.cfg.get("spotify_client_id", "")
        return self.cfg

    # -- command templates ---------------------------------------------------
    def command_templates(self) -> list[dict[str, str]]:
        """Named command templates: ``[{"name": ..., "command": ...}, ...]``."""
        return _clean_commands(self.cfg.get("commands"))

    def active_command_name(self) -> str:
        """Name of the template whose command is the active one (or "")."""
        active = (self.cfg.get("command") or "").strip()
        if not active:
            return ""
        for tpl in self.command_templates():
            if tpl["command"] == active:
                return tpl["name"]
        return ""

    def save_command_template(self, name: str, command: str, old_name: str | None = None) -> dict:
        """Add or update a named command template and make it the active one."""
        name = (name or "").strip()
        command = (command or "").strip()
        if not name:
            raise ValueError("Template name is required")
        if not command:
            raise ValueError("Command is required")
        with self._lock:
            templates = self.command_templates()
            old_name = (old_name or "").strip() or None
            idx = next((i for i, t in enumerate(templates) if t["name"] == (old_name or name)), None)
            if idx is None:
                idx = next((i for i, t in enumerate(templates) if t["name"] == name), None)
            entry = {"name": name, "command": command}
            if idx is not None:
                templates[idx] = entry
            else:
                templates.append(entry)
            self.cfg["commands"] = templates
            self.cfg["command"] = command
            save_config(self.cfg, self.config_path)
        return {"ok": True, "commands": templates, "command": command,
                "active": name}

    def delete_command_template(self, name: str) -> dict:
        """Remove a template; if it was active, switch to the first remaining one."""
        name = (name or "").strip()
        with self._lock:
            templates = self.command_templates()
            removed = next((t for t in templates if t["name"] == name), None)
            if removed is None:
                raise KeyError(f"template not found: {name}")
            templates = [t for t in templates if t["name"] != name]
            self.cfg["commands"] = templates
            if (self.cfg.get("command") or "").strip() == removed["command"]:
                # the active command was this template: fall back to the first remaining
                self.cfg["command"] = templates[0]["command"] if templates else ""
            save_config(self.cfg, self.config_path)
        return {"ok": True, "commands": templates, "command": self.cfg.get("command", ""),
                "active": self.active_command_name()}

    def activate_command_template(self, name: str) -> dict:
        """Make a saved template the active command (what ▶ Run executes)."""
        name = (name or "").strip()
        tpl = next((t for t in self.command_templates() if t["name"] == name), None)
        if tpl is None:
            raise KeyError(f"template not found: {name}")
        with self._lock:
            self.cfg["command"] = tpl["command"]
            save_config(self.cfg, self.config_path)
        return {"ok": True, "commands": self.command_templates(), "command": tpl["command"],
                "active": name}

    # -- own order / sort ---------------------------------------------------
    def set_order(self, order: list[str]) -> None:
        """Save the user's own playlist order (list of spotify ids)."""
        with self._lock:
            self.cfg["order"] = [str(o) for o in order if str(o).strip()]
            save_config(self.cfg, self.config_path)

    def missing_height(self) -> int:
        return _clamp_missing_height(self.cfg.get("missing_height", DEFAULT_MISSING_HEIGHT))

    def set_missing_height(self, height: Any) -> int:
        self.cfg["missing_height"] = _clamp_missing_height(height)
        save_config(self.cfg, self.config_path)
        return self.cfg["missing_height"]

    def set_sort(self, key: str, direction: str) -> None:
        self.cfg["sort"] = {"key": key, "dir": direction}
        save_config(self.cfg, self.config_path)

    # -- link manual decisions ------------------------------------------------
    def _find_link(self, spotify_id: str) -> dict:
        for link in self.cfg.get("playlists") or []:
            if self.link_key(link) == spotify_id:
                return link
        raise KeyError(f"link not found: {spotify_id}")

    def ignore_extra(self, spotify_id: str, traktor_key: str, ignore: bool) -> dict:
        """Mark a Traktor extra as ignored (or un-ignore it)."""
        with self._lock:
            link = self._find_link(spotify_id)
            ignored = list(link.get("ignored_extras") or [])
            if ignore and traktor_key not in ignored:
                ignored.append(traktor_key)
            if not ignore and traktor_key in ignored:
                ignored.remove(traktor_key)
            link["ignored_extras"] = ignored
            save_config(self.cfg, self.config_path)
        return link

    def ignore_missing(self, spotify_id: str, spotify_track_id: str, ignore: bool) -> dict:
        """Mark a missing Spotify track as ignored (or un-ignore it).

        Ignored missing tracks are not counted as missing and do not count
        against the coverage percentage.
        """
        with self._lock:
            link = self._find_link(spotify_id)
            if not spotify_track_id:
                raise ValueError("missing spotify track id")
            ignored = list(link.get("ignored_missing") or [])
            if ignore and spotify_track_id not in ignored:
                ignored.append(spotify_track_id)
            if not ignore and spotify_track_id in ignored:
                ignored.remove(spotify_track_id)
            link["ignored_missing"] = ignored
            save_config(self.cfg, self.config_path)
        return link

    def merge_extra(self, spotify_id: str, traktor_key: str,
                    target_spotify_id: str | None) -> dict:
        """Pair an extra Traktor track with a Spotify track (or clear it).

        ``target_spotify_id`` is the spotify track id the extra corresponds to;
        ``None``/empty removes the merge.
        """
        with self._lock:
            link = self._find_link(spotify_id)
            merges = dict(link.get("merges") or {})
            if target_spotify_id:
                # re-insert so the newest merge is last in the dict: when two
                # Traktor entries are merged to the same Spotify track, the
                # newest merge is the one that counts (see compare_link)
                merges.pop(traktor_key, None)
                merges[traktor_key] = str(target_spotify_id)
                # a merged extra is no longer an ignored one
                ignored = [k for k in (link.get("ignored_extras") or []) if k != traktor_key]
                link["ignored_extras"] = ignored
            else:
                merges.pop(traktor_key, None)
            link["merges"] = merges
            save_config(self.cfg, self.config_path)
        return link

    # -- run a command for a missing track -----------------------------------
    @staticmethod
    def _most_common_dir(paths: list[str]) -> str:
        counts: dict[str, int] = {}
        for p in paths:
            if not p:
                continue
            d = os.path.dirname(os.path.normpath(p.replace("/", os.sep)))
            if d:
                counts[d] = counts.get(d, 0) + 1
        if not counts:
            return ""
        return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]

    def playlist_file_dir(self, link: dict) -> str:
        """The folder where the playlist's own files live.

        Uses the most common directory of the files that matched a Spotify
        track (those are the "other files" of the playlist; existing files
        win over paths that do not exist).  Falls back to the extras, then to
        the collection's most common folder, then to the collection.nml folder.
        """
        compared = self.compare_link(link)
        matched = [r.get("traktor") or {} for r in (compared.get("matched_rows") or [])]
        extras = list(compared.get("extra_rows") or [])
        matched_ok = [t["path"] for t in matched if t.get("exists") and t.get("path")]
        matched_any = [t["path"] for t in matched if t.get("path")]
        extra_ok = [e["path"] for e in extras if e.get("exists") and e.get("path")]
        extra_any = [e["path"] for e in extras if e.get("path")]
        for pool in (matched_ok, matched_any, extra_ok, extra_any):
            d = self._most_common_dir(pool)
            if d and os.path.isdir(d):
                return d
        # last resort: the folder most of the whole collection lives in
        st = self._state()
        lib = st.library
        if lib is not None:
            d = self._most_common_dir([t.path for t in lib.collection.values() if t.exists])
            if d:
                return d
        nml = self.cfg.get("traktor_nml", "")
        return os.path.dirname(nml) if nml else ""

    # -- import downloaded files into Traktor ----------------------------------
    AUDIO_EXTS = (".aiff", ".aif", ".flac", ".wav", ".mp3", ".m4a", ".ogg", ".opus",
                  ".wma", ".mp4")

    @staticmethod
    def is_lossless_command(command: str) -> bool:
        """Does the command template require lossless files (``--format aiff,flac``)?

        Such a template will never download an mp3 itself; a local mp3 is what
        the user wants to replace, so it must not be treated as "already
        there" when a track is reported as existing.
        """
        cmd = (command or "").lower()
        if not cmd:
            return False
        m = re.search(r"--format(?:=|\s+)([\w,|]+)", cmd)
        if not m:
            return False
        fmts = {f.strip() for f in m.group(1).split(",") if f.strip()}
        if not fmts:
            return False
        return "mp3" not in fmts and bool(fmts & {"flac", "aiff", "aif", "wav", "alac", "wma"})

    # audio extensions that are not lossless: they are "wrong quality" when
    # the template insists on lossless
    LOSSY_EXTS = (".mp3", ".m4a", ".ogg", ".opus", ".wma")
    LOSSLESS_EXTS = (".aiff", ".aif", ".flac", ".wav", ".alac")

    def existing_file_allowed(self, path: str, command: str) -> bool:
        """Is an already-present file acceptable as the track's result?

        An mp3 (or other lossy file) is not, when the command template asks
        for lossless only (``--format aiff,flac``): it is exactly what the
        user wants to replace, so it must not count as "already there".
        Other formats and templates that accept mp3 always count.
        """
        ext = os.path.splitext(path or "")[1].lower()
        if ext in self.LOSSY_EXTS and self.is_lossless_command(command):
            return False
        return True

    def collection_file_keys(self) -> set[str]:
        """Primary keys (VOLUME+DIR+FILE, lowercased) of the current collection."""
        st = self._state()
        lib = st.library
        if lib is None:
            return set()
        return {t.key.lower() for t in lib.collection.values() if t.key}

    @staticmethod
    def _files_snapshot(cwd: str) -> set[str]:
        """The audio file paths under *cwd* (recursive) right now."""
        out: set[str] = set()
        if not cwd or not os.path.isdir(cwd):
            return out
        for root, _dirs, files in os.walk(cwd):
            for name in files:
                if name.lower().endswith(App.AUDIO_EXTS):
                    out.add(os.path.normcase(os.path.join(root, name)))
        return out

    @staticmethod
    def _track_match_text(text: str) -> str:
        """Comparable text for a file/folder/track name: fold, artists, punctuation."""
        from match import fold
        t = fold(text or "")
        for sep in (",", "&", " x ", " feat", " ft.", " ft ", " with ", " vs ", " / ", "+"):
            t = t.replace(sep, " ")
        from match import title_key
        return title_key(t).replace(" ", "")

    def _track_name_matches(self, title: str, artist: str, track: dict,
                            need_artist: bool = True, ext: str = "") -> bool:
        """Does a file/folder name contain enough of the Spotify track's title/artist?

        ``need_artist`` also requires a word of the first artist in the name.
        Downloads are often named ``01 - Title.flac`` (no artist), so for a file
        that is new in the folder the title alone is a strong enough hint.
        ``ext`` is the file's extension (``.mp3``): when the template asks for
        lossless (``--format aiff,flac``) an existing mp3 does not count as the
        track "already being there".
        """
        from match import title_base, title_key
        name = title_key(title)
        if not name:
            return False
        # an mp3 does not satisfy a lossless-only template
        if ext and ext.lower() == ".mp3" and self.is_lossless_command(track.get("_command") or ""):
            return False
        want_title = title_key(track.get("title") or "")
        want_base = title_base(track.get("title") or "") or want_title
        only_first_artist = first_artist(track.get("artist") or "")
        want_artist = title_key(only_first_artist)
        # the title (or its base form) has to appear in the name
        if want_title and want_title in name:
            title_ok = True
        elif want_base and want_base in name:
            title_ok = True
        else:
            # tolerate the title being split by the dash-separated artist prefix
            compact = name.replace(" ", "")
            title_ok = bool(want_base) and want_base.replace(" ", "") in compact
        if not title_ok:
            return False
        # when the track has an artist, require at least a hint of it
        if need_artist and want_artist:
            artist_words = [w for w in want_artist.split() if len(w) >= 3]
            if artist_words and not any(w in name for w in artist_words):
                return False
        return True

    def find_downloaded_files(self, link: dict, track: dict, cwd: str = "",
                              before: set[str] | None = None) -> list[str]:
        """Locate the file(s) downloaded for *track* in the playlist's folder.

        Looks for audio files in the playlist's folder (``cwd``, recursive)
        whose path (file name and parent folder names) matches the track's
        title/artist.  Files that were not there before the command ran win;
        files that are already in the Traktor collection are skipped unless
        they were just created.
        """
        cwd = cwd or self.playlist_file_dir(link)
        if not cwd or not os.path.isdir(cwd):
            return []
        coll = self.collection_file_keys()
        before = before or set()
        hits: list[tuple[int, str]] = []
        for root, _dirs, files in os.walk(cwd):
            for name in files:
                if not name.lower().endswith(self.AUDIO_EXTS):
                    continue
                path = os.path.join(root, name)
                norm = os.path.normcase(path)
                is_new = norm not in before
                rel = os.path.relpath(path, cwd)
                ctx = os.path.join(os.path.dirname(rel), os.path.splitext(name)[0])
                # in the collection already: only a file that is new in the
                # folder can still be meant (e.g. a downloader skipped it
                # before because it was "already on disk")
                in_coll = self._collection_key(path) in coll
                if not is_new and in_coll:
                    continue
                # brand-new files: title alone is enough (downloaders often name
                # files "01 - Title.flac"); files already there need the artist
                # too, so unrelated tracks aren't picked up
                ext = os.path.splitext(name)[1].lower()
                if is_new:
                    ok = self._track_name_matches(ctx, "", track, need_artist=False, ext=ext)
                elif not self.existing_file_allowed(path, track.get("_command") or ""):
                    # an old mp3 where the template wants lossless: it is what
                    # the user is replacing, not the track being there
                    ok = False
                else:
                    ok = self._track_name_matches(ctx, "", track, need_artist=True, ext=ext)
                if ok:
                    hits.append((0 if is_new else 1, path))
        hits.sort()
        return [p for _rank, p in hits]

    @staticmethod
    def _collection_key(path: str) -> str:
        from traktor_import import primary_key
        return primary_key(path).lower()

    def find_existing_track_files(self, link: dict, track: dict, cwd: str = "",
                                  local_only: bool = False) -> list[str]:
        """Audio files already on disk that belong to *track* (title alone).

        Used when the downloader reported the track as "already exists": the
        file that is there (in the playlist folder or anywhere in the Traktor
        collection's folders) is added to the playlist / collection, even when
        it is an mp3 that the template's quality conditions would not have
        picked (the user still wants the track in Traktor).
        """
        cwd = cwd or self.playlist_file_dir(link)
        hits: list[str] = []
        seen: set[str] = set()
        roots: list[str] = []
        if cwd and os.path.isdir(cwd):
            roots.append(cwd)
        # also the folders the collection's files live in (the track may be
        # in a sibling folder, or in the library but not in this playlist).
        # Never walk a drive root or a huge folder: a collection may contain
        # a stray entry whose folder is a whole drive - walking that would
        # take minutes.
        lib = None if local_only else self._state().library
        if lib is not None:
            for t in lib.collection.values():
                d = os.path.dirname(t.path) if t.path else ""
                if not d or d in roots or not os.path.isdir(d):
                    continue
                if os.path.dirname(d) == d:          # a drive root (X:\\), not a folder
                    continue
                try:
                    if len(os.listdir(d)) > 500:
                        continue
                except OSError:
                    continue
                roots.append(d)
        for root in roots:
            for r, _dirs, files in os.walk(root):
                for name in files:
                    if not name.lower().endswith(self.AUDIO_EXTS):
                        continue
                    path = os.path.join(r, name)
                    norm = os.path.normcase(path)
                    if norm in seen:
                        continue
                    seen.add(norm)
                    rel = os.path.relpath(path, root)
                    ctx = os.path.join(os.path.dirname(rel), os.path.splitext(name)[0])
                    # title alone: the downloader said the track already exists,
                    # so the file that is there is the result.  An mp3 does not
                    # count when the template asks for lossless: it is what the
                    # user wants to replace, not "already there".
                    ext = os.path.splitext(name)[1].lower()
                    if not self.existing_file_allowed(path, track.get("_command") or ""):
                        continue
                    if self._track_name_matches(ctx, "", track, need_artist=False, ext=ext):
                        hits.append(path)
        # prefer lossless files when several formats of the same track exist
        hits.sort(key=lambda p: (0 if p.lower().endswith((".flac", ".aiff", ".aif", ".wav")) else 1, p))
        return hits

    # output lines in which a downloader reports the file it saved:
    # "[002] SongJob: succeeded: …, / …: downloading: …, / downloaded: …"
    _RESULT_LINE_RE = re.compile(
        r"(?i)\b(?:succeeded|downloading|downloaded|saved|complete|completed|finished)\b")
    _AUDIO_EXT_RE = re.compile(r"\.(?:flac|aiff|aif|wav|mp3|m4a|ogg|opus|wma|mp4)(?![\w])", re.I)

    def _files_after(self, job: dict) -> list[str]:
        """Audio files in the job's folder that did NOT exist before the run.

        Only new files: an mtime check would also catch files another job
        downloaded seconds earlier (jobs run back to back).
        """
        cwd = job.get("cwd") or ""
        if not cwd or not os.path.isdir(cwd):
            return []
        before = job.get("_before") or set()
        out: list[str] = []
        for root, _dirs, files in os.walk(cwd):
            for name in files:
                if not name.lower().endswith(self.AUDIO_EXTS):
                    continue
                path = os.path.join(root, name)
                if os.path.normcase(path) not in before:
                    out.append(path)
        return out

    def _result_files(self, job: dict) -> list[str]:
        """Audio files named in the job's output (absolute paths or in cwd).

        Downloaders print the target file, so this finds the result even when
        the file name lacks the track title (e.g. "01 - BALANCE.flac") and the
        file was already there before the command ran.  The path is taken
        from the end of the line (file names may contain spaces, "&" and
        brackets): after the last ": " that precedes the extension.
        """
        cwd = job.get("cwd") or ""
        out: list[str] = []
        seen: set[str] = set()
        for line in job.get("output") or []:
            if not self._RESULT_LINE_RE.search(line):
                continue
            for m in self._AUDIO_EXT_RE.finditer(line):
                end = m.end()
                # "...flac.incomplete" or an "Output: <abs path>" line
                if line[end:end + 11].lower() == ".incomplete":
                    s = line.rfind("Output:", 0, end)
                    p = line[s + 7:end].strip() if s >= 0 else ""
                    if not p or not os.path.isabs(p):
                        continue
                else:
                    colon = line.rfind(": ", 0, end)
                    p = line[colon + 2:end] if colon >= 0 else line[:end].strip()
                    if not p:
                        continue
                    if not os.path.isabs(p):
                        p = self._locate_output_path(cwd, p)
                        if not p:
                            continue
                p = os.path.normpath(p)
                norm = os.path.normcase(p)
                if p and norm not in seen and os.path.isfile(p):
                    seen.add(norm)
                    out.append(p)
        return out

    @staticmethod
    def _locate_output_path(cwd: str, reported: str) -> str:
        """Find the local file a downloader's reported path refers to.

        Sockseek prints the sender's path (peer/../Artist/Title.flac) while
        the file is saved in the working directory (usually directly by its
        file name).  Try the tail parts joined to cwd, and finally the bare
        file name in cwd.
        """
        if not cwd:
            return ""
        parts = [x for x in reported.replace("/", "\\").split("\\") if x and x != ".."]
        cands = [os.path.join(cwd, *parts[i:]) for i in range(len(parts) - 1)]
        cands.append(os.path.join(cwd, parts[-1] if parts else reported))
        for c in cands:
            if os.path.isfile(c):
                return c
        return ""

    def plan_traktor_import(self, job_id: str) -> dict:
        """What importing the job's downloaded file into its Traktor playlist would do."""
        job = self.get_job(job_id)
        if job is None:
            raise KeyError("job not found")
        link = self._find_link(job.get("playlist_id") or "")
        track = dict(job.get("_track") or {"title": job.get("title") or "",
                                           "artist": job.get("artist") or ""})
        # the command template decides whether an old mp3 counts as "exists"
        track["_command"] = job.get("command") or ""
        traktor_path = str(link.get("traktor") or "")
        # 1) files the run reported as its result (new or rewritten);
        # 2) otherwise new files in the folder named after the track
        #    (matched on the title alone for a brand-new file);
        # 3) the downloader said "already exists": the track is on disk, but an
        #    existing file may be the wrong quality (e.g. an mp3 where the
        #    template asks for flac/aiff) — offer the folder/collection file
        #    named after the track (title alone) so it still lands in Traktor
        files: list[str] = list(job.get("result_files") or [])
        if not files:
            files = self.find_downloaded_files(link, track, job.get("cwd") or "",
                                               job.get("_before") or set())
        if not files and any("already exists" in line.lower()
                             for line in (job.get("output") or [])):
            # an existing mp3 only counts as "already there" when the template
            # accepts mp3s; when it asks for lossless, an mp3 is what the user
            # wants to replace, so it is not offered as the result
            files = self.find_existing_track_files(link, track, job.get("cwd") or "",
                                                       local_only=True)
        out = traktor_import.plan_import(self.cfg.get("traktor_nml", ""), traktor_path, files,
                                         track=track)
        out["job_id"] = job_id
        out["files"] = files
        out["traktor_playlist"] = traktor_path
        out["traktor_open"] = self.traktor_running()
        # remember the plan with the job (also survives a page reload)
        with self._lock:
            job["_plan"] = out
        return out

    @staticmethod
    def traktor_running() -> bool:
        """True when a Traktor process is running (it would overwrite the NML on exit)."""
        if os.name != "nt":
            return False
        try:
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq Traktor.exe", "/NH"],
                capture_output=True, text=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout or ""
        except Exception:  # noqa: BLE001 - best effort
            return False
        return "traktor.exe" in out.lower()

    def import_job_to_traktor(self, job_id: str, files: list[str] | None = None,
                              allow_existing_mp3: bool = True) -> dict:
        """Add the job's downloaded file(s) to the link's Traktor playlist.

        Edits collection.nml (with a backup first).  Refuses while Traktor is
        running.  After the write the library is re-read so the track shows
        up as matched in the comparison.
        """
        job = self.get_job(job_id)
        if job is None:
            raise KeyError("job not found")
        link = self._find_link(job.get("playlist_id") or "")
        traktor_path = str(link.get("traktor") or "")
        track = dict(job.get("_track") or {"title": job.get("title") or "",
                                           "artist": job.get("artist") or ""})
        track["_command"] = job.get("command") or ""
        if files is None:
            files = self.find_downloaded_files(link, track, job.get("cwd") or "",
                                               job.get("_before") or set())
            if not files:
                files = list(job.get("result_files") or [])
            if not files and any("already exists" in line.lower()
                                 for line in (job.get("output") or [])):
                files = self.find_existing_track_files(link, track, job.get("cwd") or "",
                                                       local_only=True)
            # an mp3 is only refused when explicitly asked to (template asks
            # for lossless); by default the user still wants it in Traktor
            if files and not allow_existing_mp3:
                files = [f for f in files if not f.lower().endswith(".mp3")]
        if self.traktor_running():
            raise ValueError("Traktor is open — close Traktor first (it rewrites collection.nml on exit)")
        nml = self.cfg.get("traktor_nml", "")
        if not nml or not os.path.isfile(nml):
            raise ValueError("collection.nml not found (set it in Settings)")
        if not traktor_path:
            raise ValueError("This link has no Traktor playlist")
        res = traktor_import.import_files(nml, traktor_path, list(files), track=track)
        if res.get("error"):
            raise ValueError(res["error"])
        res["job_id"] = job_id
        res["traktor_playlist"] = traktor_path
        # re-read the collection so the comparison picks up the new tracks
        self.refresh(force=True)
        # the job no longer needs its "before" snapshot for this file
        res["traktor_open"] = False
        return res

    # -- link level: add/fix everything for a playlist in one go ----------------
    def _artist_matches_file(self, path: str, track: dict) -> bool:
        """Does the file's name contain the first artist (or a word of it)?"""
        from match import title_key
        first = title_key(first_artist((track or {}).get("artist") or ""))
        words = [w for w in first.split() if len(w) >= 3]
        if not words:
            return False
        name = title_key(os.path.splitext(os.path.basename(path))[0])
        return any(w in name for w in words)

    _VERSION_MARKERS = ("remix", "rmx", "vip", "bootleg", "flip", "edit", "dub",
                        "refix", "rework", "remake", "mashup")

    @classmethod
    def _version_marker(cls, title: str) -> str:
        """The version word of a track title ("remix", "vip", ...) or "".

        "Energy In Motion - A.M.C Remix" -> "remix": a file whose name does not
        contain "remix" is the original, not this track.
        """
        from match import title_key
        words = set(title_key(title or "").split())
        for w in cls._VERSION_MARKERS:
            if w in words:
                return w
        return ""

    @staticmethod
    def _title_words_match(stem: str, track: dict) -> bool:
        """All title words (3+ chars) appear as whole words in the file name.

        "I Like It Bad" does not match "I LIKE IT" (extra word "bad"), while
        "01 - Stay Focused" matches "Stay Focused".  A running word check
        prevents substring matches from picking a different song.
        """
        from match import _tokens, title_key
        title = (track or {}).get("title") or ""
        want = _tokens(title)
        if not want:
            return False
        have = set(title_key(stem).split())
        if not all(w in have for w in want):
            return False
        # and no extra word that is not in the title at all (a track number
        # may be in the name: "01 - Title")
        title_words = set(title_key(title).split())
        extra = [w for w in have if w not in title_words and not w.isdigit()]
        return not extra

    @staticmethod
    def _entry_matches_other_spotify(compared: dict, traktor_key: str, spotify_id: str) -> bool:
        """Is this collection entry already matched (or merged) to another
        Spotify track of the playlist (a remix vs. its original, say)?"""
        want = (traktor_key or "").lower()
        if not want:
            return False
        for m in compared.get("matched_rows") or []:
            tr = m.get("traktor") or {}
            if (tr.get("key") or "").lower() == want:
                sp = (m.get("spotify") or {}).get("spotify_id") or ""
                if sp and sp != spotify_id:
                    return True
        for k, v in (compared.get("merges") or {}).items():
            if (k or "").lower() == want and v and v != spotify_id:
                return True
        return False

    @staticmethod
    def _name_has_artist_part(stem: str) -> bool:
        """Does the file name look like it names an artist ("Artist - Title")?

        "01 - Title" / "01. Title" / "Title (Remix)" do not; "Artist - Title",
        "Artist_Title" and "Artist_Album_01_Title" do.
        """
        s = stem.strip()
        if " - " in s or "_" in s or " -" in s:
            head = re.split(r" - |_", s, 1)[0].strip()
            # a leading track number ("01 - Title") is not an artist
            if not re.fullmatch(r"(?i)(?:disc\s*)?\d+(?:[.)]|$)?", head or ""):
                return True
        # "Artist. Title" / "Artist - Title" already covered; "Artist, Other - Title" too
        return False

    def _pick_missing_file(self, link: dict, track: dict, playlist_keys: set[str],
                           nml: str, playlist: str) -> tuple[str, str, str]:
        """Pick the file on disk for a missing track.

        Returns ``(path, action, reason)``.  Candidates come from the
        playlist's own folder first, then the collection's other folders; a
        file is only used when its name carries the artist too (title-only
        matches pick up unrelated tracks, e.g. "Back to Your Roots" for
        "Back To You").  Preference order:
        1. a candidate already in the Traktor playlist (no new row; maybe a
           metadata fix) — newest first;
        2. a candidate not in the collection yet (new download) — newest first,
           title-only is fine for these;
        3. a candidate in the collection only (add it to the playlist).
        """
        cwd = self.playlist_file_dir(link)
        cands: list[str] = []
        for pool in (True, False):
            for f in self.find_existing_track_files(link, track, cwd, local_only=pool):
                if f not in cands:
                    cands.append(f)
        if not cands:
            return "", "none", "no file on disk"
        # keep files whose name has the artist (or the title matches exactly)
        from match import title_key
        want_title = title_key(track.get("title") or "")
        # a remix / VIP / edit ... must say so in the file name: the original
        # file is not the remix (and vice versa)
        need_marker = self._version_marker(track.get("title") or "")
        named = []
        for f in cands:
            stem = os.path.splitext(os.path.basename(f))[0]
            key = title_key(stem)
            if need_marker and need_marker not in key.split():
                continue
            if self._artist_matches_file(f, track):
                named.append(f)
                continue
            # no artist word in the name: acceptable when the name is
            # "01 - Title" (no artist claim) or when the artist part of an
            # "Artist - Title" / "Artist_Album_Track_Title" name is missing
            has_artist_claim = self._name_has_artist_part(stem)
            if not has_artist_claim and want_title and self._title_words_match(stem, track):
                named.append(f)
        cands = named
        if not cands:
            return "", "none", "no file matches the artist"
        coll = self.collection_file_keys()
        in_pl = {k.lower() for k in playlist_keys}

        def rank(f: str) -> tuple:
            k = self._collection_key(f)
            try:
                mtime = os.path.getmtime(f)
            except OSError:
                mtime = 0.0
            if k in in_pl:
                group = 0
            elif k not in coll:
                group = 1        # a fresh download: not in the collection yet
            else:
                group = 2        # in the collection (another playlist)
            return (group, -mtime)

        cands.sort(key=rank)
        pick = cands[0]
        k = self._collection_key(pick)
        if k in in_pl:
            return pick, "check", ""
        if k not in coll:
            return pick, "add", ""
        return pick, "add", "in the Traktor collection but not in this playlist"

    def plan_link_traktor_import(self, playlist_id: str) -> dict:
        """For every missing track of a link: is the file on disk, and what
        would importing it into Traktor do?

        Returns ``{"playlist", "traktor_playlist", "items": [...],
        "total": n, "addable": n, "fixable": n, "traktor_open"}``.  Each item:
        ``{"spotify_id", "title", "artist", "files", "action", "reason"}``
        with ``action``:

        * ``add``  — file on disk, not in the Traktor playlist yet (added to
                     the playlist; a new collection entry is made if the file
                     is not in the collection);
        * ``fix``  — file already in the playlist, but the collection entry's
                     TITLE/ARTIST differ from the Spotify track;
        * ``ok``   — file already in the playlist with matching metadata;
        * ``none`` — no usable file on disk (``reason`` says why).
        Nothing is written.
        """
        link = self._find_link(playlist_id)
        traktor_path = str(link.get("traktor") or "")
        nml = self.cfg.get("traktor_nml", "")
        compared = self.compare_link(link)
        cmd = self.cfg.get("command") or ""
        out: dict = {"playlist": playlist_id, "traktor_playlist": traktor_path,
                     "items": [], "total": 0, "addable": 0, "fixable": 0,
                     "traktor_open": self.traktor_running()}
        text = ""
        if nml and os.path.isfile(nml):
            try:
                with open(nml, "r", encoding="utf-8", newline="") as fh:
                    text = fh.read()
            except OSError:
                text = ""
        pl_node = traktor_import.find_playlist(text, traktor_path) if text else None
        playlist_keys = set(traktor_import.playlist_keys(text, pl_node)) if pl_node else set()
        for m in compared.get("missing_rows") or []:
            sp = m.get("spotify") or {}
            track = {"title": sp.get("title") or "", "artist": sp.get("artist") or "",
                     "_command": cmd, "spotify_id": sp.get("spotify_id") or ""}
            item = {"spotify_id": track["spotify_id"], "title": track["title"],
                    "artist": track["artist"], "files": [], "action": "none",
                    "reason": "no file on disk"}
            if text:
                pick, action, reason = self._pick_missing_file(
                    link, track, playlist_keys, nml, traktor_path)
                if pick:
                    item["files"] = [pick]
                    item["reason"] = reason
                    if action == "add":
                        item["action"] = "add"
                    elif action == "check":
                        # it is in the playlist: does the entry match the track?
                        plan = traktor_import.plan_import(nml, traktor_path, [pick], track=track)
                        if plan.get("metadata_to_fix"):
                            # the entry belongs to another track of this playlist
                            # (same title, e.g. a remix and its original): the
                            # file is taken; renaming it would just break the
                            # other match, so leave it alone
                            key = self._collection_key(pick)
                            entry = (plan.get("metadata_to_fix") or [{}])[0]
                            if self._entry_matches_other_spotify(compared, key, track["spotify_id"]):
                                item["action"] = "none"
                                item["reason"] = "file is already in the playlist for another version of the track"
                            else:
                                item["action"] = "fix"
                        elif plan.get("already_in_playlist"):
                            item["action"] = "ok"
                            item["reason"] = "already in Traktor playlist"
                        else:
                            item["reason"] = "not in the Traktor playlist"
            out["items"].append(item)
        out["total"] = len(out["items"])
        out["addable"] = sum(1 for i in out["items"] if i["action"] == "add")
        out["fixable"] = sum(1 for i in out["items"] if i["action"] == "fix")
        return out

    def import_link_to_traktor(self, playlist_id: str, items: list[dict] | None = None) -> dict:
        """Add + fix in one go: everything a :meth:`plan_link_traktor_import` planned.

        ``items`` is the plan's list (or a subset: ``[{"spotify_id", "files"}]``);
        when omitted the plan is recomputed.  Files are added to the playlist
        (new collection entries when needed) and collection entries whose
        TITLE/ARTIST differ from the Spotify track are corrected.  One
        collection.nml edit, one backup.  Refuses while Traktor is running.
        """
        link = self._find_link(playlist_id)
        traktor_path = str(link.get("traktor") or "")
        if self.traktor_running():
            raise ValueError("Traktor is open — close Traktor first (it rewrites collection.nml on exit)")
        nml = self.cfg.get("traktor_nml", "")
        if not nml or not os.path.isfile(nml):
            raise ValueError("collection.nml not found (set it in Settings)")
        if not traktor_path:
            raise ValueError("This link has no Traktor playlist")
        plan = self.plan_link_traktor_import(playlist_id)
        by_id = {i["spotify_id"]: i for i in plan["items"] if i["action"] in ("add", "fix")}
        chosen = []
        if items is not None:
            for it in items:
                sid = str(it.get("spotify_id") or "")
                if sid in by_id:
                    chosen.append(by_id[sid])
        else:
            chosen = list(by_id.values())
        if not chosen:
            return {"error": "", "added_count": 0, "added_to_playlist_count": 0,
                    "fixed_metadata": 0, "backup": "", "items": [],
                    "traktor_playlist": traktor_path}
        # the missing track metadata (Spotify) is what fixes the entries
        compared = self.compare_link(link)
        sp_by_id = {}
        for m in compared.get("missing_rows") or []:
            sp = m.get("spotify") or {}
            if sp.get("spotify_id"):
                sp_by_id[sp["spotify_id"]] = sp
        # one collection.nml edit for the whole batch: (file, track) pairs
        pairs: list[tuple[str, dict]] = []
        for it in chosen:
            sp = sp_by_id.get(it["spotify_id"]) or {"title": it["title"], "artist": it["artist"]}
            track = {"title": sp.get("title") or it["title"], "artist": sp.get("artist") or it["artist"]}
            for f in (it.get("files") or []):
                pairs.append((f, track))
        res = traktor_import.import_many(nml, traktor_path, pairs)
        if res.get("error"):
            raise ValueError(res["error"])
        res["traktor_playlist"] = traktor_path
        self.refresh(force=True)
        res["traktor_open"] = False
        return res

    def _command_template(self, link: dict) -> str:
        tpl = (link.get("command") or self.cfg.get("command") or "").strip()
        return str(tpl)

    def run_command(self, spotify_id: str, spotify_track_id: str) -> dict:
        """Launch the configured command for one missing Spotify track.

        The command template comes from the link's ``command`` or the global
        ``command`` config value.  Placeholders: ``{link}`` (the Spotify track
        URL), ``{spotify_id}``, ``{title}``, ``{artist}``.  It is started with
        its working directory set to the folder where the playlist's files
        live (so relative paths / "download here" land next to the other
        tracks of the playlist).

        The process' stdout + stderr are captured into a *job* that can be
        followed live with :meth:`get_job` / :meth:`list_jobs` (the UI shows
        the output in a panel).
        """
        link = self._find_link(spotify_id)
        template = self._command_template(link)
        if not template:
            raise ValueError("No command configured (Settings → Missing-track command)")
        if not spotify_track_id:
            raise ValueError("missing spotify track id")
        track = self._find_spotify_track(spotify_id, spotify_track_id)
        raw = self._find_spotify_track_raw(spotify_id, spotify_track_id) or {}
        title = (track.title if track else "") or ""
        artists_all = raw.get("artists") if isinstance(raw.get("artists"), list) else None
        artist = (track.artist if track else "") or ""
        artist_first = first_artist(artist, [str(a) for a in artists_all if str(a).strip()]
                                    if artists_all else None)
        values = {
            "link": f"https://open.spotify.com/track/{spotify_track_id}",
            "spotify_id": spotify_track_id,
            "title": title,
            "artist": artist_first,      # only the first artist
            "artists": artist,           # all artists, as shown in the UI
        }
        # split the template like a shell would (keep Windows path backslashes)
        try:
            parts = shlex.split(template, posix=False)
        except ValueError as exc:
            raise ValueError(f"Bad command template: {exc}") from None
        argv: list[str] = []
        for part in parts:
            if len(part) >= 2 and part[0] == part[-1] and part[0] in "\"'":
                part = part[1:-1]
            for key, val in values.items():
                part = part.replace("{" + key + "}", val)
            argv.append(part)
        if not argv:
            raise ValueError("Command is empty")
        cwd = self.playlist_file_dir(link)
        if cwd and not os.path.isdir(cwd):
            cwd = ""
        # where this track's downloaded file is looked for (import to Traktor)
        try:
            before = self.collection_file_keys()
        except Exception:  # noqa: BLE001 - the job must not fail on this
            before = None
        cmdline = subprocess.list2cmdline(argv)
        job = self._new_job(spotify_id, spotify_track_id, title, artist, cmdline, argv, cwd,
                            values["link"])
        # remembered for the "add to Traktor" step after the command finished
        job["_track"] = {"title": title, "artist": artist, "duration_ms": int(
            (track.duration_ms if track else 0) or 0)}
        job["_before"] = self._files_snapshot(cwd) if cwd else set()
        job["_before_collection"] = before
        job["_result_files"] = self._result_files(job) if cwd else []
        # Only one command runs at a time: start it now if nothing is running,
        # otherwise it waits in the queue (status "queued") until it is its turn.
        self._start_or_queue_locked(job)
        return {"ok": True, "job_id": job["id"], "pid": job.get("pid"),
                "command": cmdline, "argv": argv, "cwd": cwd, "link": values["link"],
                "spotify_id": spotify_track_id, "status": job["status"],
                "job": self._job_public(job)}

    # -- command jobs (captured output) ----------------------------------------
    JOB_OUTPUT_LIMIT = 4000        # lines kept per job
    JOB_HISTORY_LIMIT = 30         # jobs kept in memory

    def _new_job(self, playlist_id: str, spotify_track_id: str, title: str, artist: str,
                 command: str, argv: list[str], cwd: str, link: str) -> dict:
        with self._lock:
            jobs = getattr(self, "_jobs", None)
            if jobs is None:
                jobs = self._jobs = []
            self._job_seq = getattr(self, "_job_seq", 0) + 1
            job = {
                "id": f"j{self._job_seq}",
                "playlist_id": playlist_id,
                "spotify_id": spotify_track_id,
                "title": title,
                "artist": artist,
                "command": command,
                "argv": argv,
                "cwd": cwd,
                "link": link,
                "pid": None,
                # queued -> running -> done | failed
                "status": "queued",
                "returncode": None,
                "started_at": None,
                "ended_at": None,
                "output": [],             # captured stdout+stderr lines
                "error": "",
            }
            jobs.insert(0, job)
            del jobs[self.JOB_HISTORY_LIMIT:]
            return job

    def _start_or_queue_locked(self, job: dict) -> bool:
        """Start *job* unless another command is running (then queue it).

        Must be called with ``self._lock`` held.  Returns True when the job
        was started now, False when it is queued.
        """
        running = [j for j in (getattr(self, "_jobs", []) or [])
                   if j["status"] == "running"]
        if running:
            job["status"] = "queued"
            return False
        self._start_job_locked(job)
        return True

    def _start_job_locked(self, job: dict) -> None:
        """Spawn the process for a job.  Call with ``self._lock`` held."""
        argv = job["argv"]
        cwd = job.get("cwd") or ""
        kwargs: dict[str, Any] = {
            "cwd": cwd or None,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if os.name == "nt":
            # no flashing console window; output goes to our pipe
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        job["started_at"] = time.time()
        try:
            proc = subprocess.Popen(argv, **kwargs)
        except FileNotFoundError:
            job["status"] = "failed"
            job["error"] = f"Command not found: {argv[0]}"
            job["ended_at"] = time.time()
            job["output"].append(job["error"])
            self._pump_queue_locked()
            return
        except OSError as exc:
            job["status"] = "failed"
            job["error"] = f"Could not run command: {exc}"
            job["ended_at"] = time.time()
            job["output"].append(job["error"])
            self._pump_queue_locked()
            return
        job["pid"] = proc.pid
        job["status"] = "running"
        job["_proc"] = proc
        reader = threading.Thread(target=self._read_job_output, args=(job["id"], proc),
                                  daemon=True)
        reader.start()

    def _pump_queue_locked(self) -> None:
        """Start the next queued job if no command is running.  Lock held."""
        jobs = getattr(self, "_jobs", []) or []
        if any(j["status"] == "running" for j in jobs):
            return
        queued = [j for j in jobs if j["status"] == "queued"]
        if not queued:
            return
        # jobs are newest first: the oldest queued job runs next (FIFO)
        self._start_job_locked(queued[-1])

    def _fail_job(self, job_id: str, message: str) -> None:
        job = self.get_job(job_id)
        if job is not None:
            with self._lock:
                job["status"] = "failed"
                job["error"] = message
                job["ended_at"] = time.time()
                job["output"].append(message)

    def _read_job_output(self, job_id: str, proc) -> None:
        job = self.get_job(job_id)
        if job is None:
            return
        try:
            stream = proc.stdout
            if stream is not None:
                for raw in iter(stream.readline, ""):
                    line = raw.rstrip("\r\n")
                    with self._lock:
                        if len(job["output"]) < self.JOB_OUTPUT_LIMIT:
                            job["output"].append(line)
                        elif len(job["output"]) == self.JOB_OUTPUT_LIMIT:
                            job["output"].append("… (output truncated)")
            rc = proc.wait()
            with self._lock:
                job["returncode"] = rc
                job["status"] = "done" if rc == 0 else "failed"
                job["ended_at"] = time.time()
            # did this run leave a file behind?  remembered so the panel can
            # offer to add it to the Traktor playlist.  Files the output names
            # are exact (the downloader prints the file it saved); only when
            # the output says nothing useful are new files in the folder used,
            # and only those named after this track.
            try:
                left = self._result_files(job)
                if not left:
                    track = job.get("_track") or {}
                    cwd = job.get("cwd") or ""
                    left = []
                    for f in self._files_after(job):
                        rel = os.path.relpath(f, cwd) if cwd else os.path.basename(f)
                        ctx = os.path.join(os.path.dirname(rel), os.path.splitext(rel)[0])
                        ext = os.path.splitext(f)[1].lower()
                        if self._track_name_matches(ctx, "", track, need_artist=False, ext=ext):
                            left.append(f)
                with self._lock:
                    job["result_files"] = left
            except Exception:  # noqa: BLE001 - never fail the job reader on this
                pass
        except Exception as exc:  # noqa: BLE001 - keep the job alive
            with self._lock:
                job["status"] = "failed"
                job["error"] = f"{type(exc).__name__}: {exc}"
                job["ended_at"] = time.time()
        finally:
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except OSError:
                pass
            with self._lock:
                self._pump_queue_locked()

    @staticmethod
    def _job_public(job: dict) -> dict:
        """JSON-friendly view of a job (no process handle)."""
        out = {k: v for k, v in job.items() if not k.startswith("_") and k != "argv"}
        # the import plan is saved with the job, so the panel still offers
        # "Add to Traktor" after a reload / server restart
        plan = job.get("_plan")
        if plan is not None:
            out["traktor_import"] = plan
        return out

    def get_job(self, job_id: str) -> dict | None:
        with self._lock:
            for job in getattr(self, "_jobs", []) or []:
                if job["id"] == job_id:
                    return job
        return None

    def list_jobs(self) -> list[dict]:
        with self._lock:
            return [self._job_public(j) for j in (getattr(self, "_jobs", []) or [])]

    def _find_spotify_track_raw(self, spotify_id: str, spotify_track_id: str) -> dict | None:
        """The raw cached dict for a Spotify track id (incl. the artists list)."""
        try:
            pl = self.spotify.fetch_playlist(spotify_id, use_cache=True)
        except SpotifyError:
            return None
        for t in pl.tracks:
            if (t.get("spotify_id") or "") == spotify_track_id:
                return t
        return None

    def _find_spotify_track(self, spotify_id: str, spotify_track_id: str):
        """The SpotifyTrack for an id from the linked playlist snapshot."""
        t = self._find_spotify_track_raw(spotify_id, spotify_track_id)
        if t is None:
            return None
        return SpotifyTrack(title=t.get("title") or "", artist=t.get("artist") or "",
                            album=t.get("album") or "", isrc=t.get("isrc") or "",
                            spotify_id=t.get("spotify_id") or "",
                            duration_ms=int(t.get("duration_ms") or 0),
                            image=t.get("image") or "")

    # -- spotify write operations ---------------------------------------------
    def search_tracks(self, query: str, limit: int = 10) -> list[dict]:
        return self.spotify.search_tracks(query, limit=limit)

    def add_spotify_track(self, playlist_id: str, spotify_track_id: str) -> dict:
        """Add a track (by Spotify id) to the linked Spotify playlist.

        After the write the playlist snapshot is refreshed so the overview
        immediately reflects the change.
        """
        if not spotify_track_id:
            raise ValueError("missing spotify track id")
        uri = f"spotify:track:{spotify_track_id}"
        snapshot = self.spotify.add_tracks_to_playlist(playlist_id, [uri])
        self.spotify.invalidate(playlist_id)
        try:
            self.spotify.fetch_playlist(playlist_id, use_cache=False)
        except SpotifyError:
            pass  # write succeeded; refresh will retry later
        return {"ok": True, "snapshot_id": snapshot, "uri": uri}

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

    # -- manual decisions stored on a link -----------------------------------
    @staticmethod
    def _link_merges(link: dict) -> dict[str, str]:
        """traktor key -> spotify id: extras manually treated as a Spotify track."""
        merges = link.get("merges") or {}
        return {str(k): str(v) for k, v in merges.items() if k and v}

    @staticmethod
    def _link_ignored(link: dict) -> set[str]:
        return {str(k) for k in (link.get("ignored_extras") or []) if k}

    @staticmethod
    def _link_ignored_missing(link: dict) -> set[str]:
        """Spotify track ids the user marked as "ignore when missing"."""
        return {str(k) for k in (link.get("ignored_missing") or []) if k}

    def _spotify_track_dict(self, sp: SpotifyTrack) -> dict:
        return {"title": sp.title, "artist": sp.artist, "album": sp.album,
                "isrc": sp.isrc, "spotify_id": sp.spotify_id,
                "duration_ms": sp.duration_ms, "image": sp.image}

    def _traktor_track_dict(self, tr: TraktorTrack) -> dict:
        return {"title": tr.title, "artist": tr.artist, "path": tr.path,
                "exists": tr.exists, "key": tr.key}

    AUTO_MERGE_DURATION_TOL = 5.0       # seconds: same title + similar length

    @staticmethod
    def _auto_merge_pairs(sp_tracks, candidates, missing_idx: list[int],
                          unused_idx: list[int]) -> dict[int, int]:
        """Pair Traktor extras with still-missing Spotify tracks automatically.

        An extra is merged with the missing track when
        * the normalised titles are equal ("Bristol Style" == "bristol style"),
        * both durations are known and within AUTO_MERGE_DURATION_TOL seconds
          (the artist in the Traktor entry is often wrong — a label name or a
          stale tag — so the artist is only a tie-breaker, not a requirement),
        * when several candidates share the title/duration the best artist
          similarity wins (old -> new).
        Returns ``{spotify_index: candidate_index}``.
        """
        from match import artist_similarity, artist_tokens, title_key
        tol = App.AUTO_MERGE_DURATION_TOL
        pairs: list[tuple[float, float, int, int]] = []   # (artist_sim, -dt, i, j)
        for i in missing_idx:
            sp = sp_tracks[i]
            sk = title_key(sp.title)
            if not sk:
                continue
            sp_sec = (sp.duration_ms or 0) / 1000.0
            if sp_sec <= 0:
                continue
            for j in unused_idx:
                tr = candidates[j]
                if title_key(tr.title) != sk:
                    continue
                tr_sec = tr.playtime or 0.0
                if tr_sec <= 0:
                    continue
                dt = abs(tr_sec - sp_sec)
                if dt > tol:
                    continue
                a_sim = artist_similarity(artist_tokens(tr.artist), artist_tokens(sp.artist))
                pairs.append((a_sim, -dt, i, j))
        pairs.sort(key=lambda p: (p[0], p[1]), reverse=True)
        out: dict[int, int] = {}
        used_j: set[int] = set()
        for _a, _d, i, j in pairs:
            if i in out or j in used_j:
                continue
            out[i] = j
            used_j.add(j)
        return out

    def compare_link(self, link: dict) -> dict[str, Any]:
        """Compare one playlist link and return matched / missing / extra data.

        A link can carry manual overrides:

        * ``merges``  ``{traktor_key: spotify_id}`` — the extra is manually
          regarded as that Spotify track (counts as matched, no longer extra);
        * ``ignored_extras`` ``[traktor_key, ...]`` — extras that are fine and
          should not be reported (hidden from the extra list / count);
        * ``ignored_missing`` ``[spotify_id, ...]`` — missing Spotify tracks
          the user does not care about: they no longer count as missing and
          do not hurt the coverage percentage.
        """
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

        merges = self._link_merges(link)          # traktor key -> spotify id
        ignored = self._link_ignored(link)        # set of traktor keys
        ignored_missing = self._link_ignored_missing(link)  # spotify track ids

        # manual merges: map spotify index -> (traktor candidate index or None)
        key_to_idx = {tr.key: j for j, tr in enumerate(candidates)}
        manual: dict[int, int] = {}               # spotify index -> candidate index
        # a merge added later (the last entry in the dict) wins when two
        # Traktor entries are merged to the same Spotify track (e.g. the same
        # file in two folders): the most recent merge is the one that counts
        for tkey, sp_spotify_id in merges.items():
            j = key_to_idx.get(tkey)
            if j is None:
                continue
            for i, sp in enumerate(sp_tracks):
                if sp.spotify_id == sp_spotify_id:
                    manual[i] = j          # later entries override earlier ones
                    break

        # auto-match only the Spotify tracks that were not merged manually
        auto_input = [sp for i, sp in enumerate(sp_tracks) if i not in manual]
        auto_map = {i: n for n, i in enumerate(range(len(sp_tracks))) if i not in manual}
        index = build_title_index(candidates)
        auto_matches = match_tracks(auto_input, index)
        # re-key auto matches back onto the original Spotify indexes
        orig_idx = [i for i in range(len(sp_tracks)) if i not in manual]
        auto_by_origin: dict[int, Any] = {orig_idx[n]: m for n, m in auto_matches.items()}

        matched_rows = []
        missing_rows = []
        ignored_missing_rows = []
        used_cand: set[int] = set(manual.values())
        # Auto-merge: a Traktor extra whose title is exactly the title of a
        # still-missing Spotify track and whose duration matches (the artist
        # in the Traktor metadata is often wrong — a label name like
        # "Born On Road", old tag — so the artist can't be trusted here).
        # A different duration means a different song ("TEST ME" 172s vs
        # "Test Me" 223s) and is NOT merged.
        auto_merge: dict[int, int] = {}
        missing_idx = [i for i, sp in enumerate(sp_tracks)
                       if i not in manual and i not in auto_by_origin]
        unused_idx = [j for j in range(len(candidates)) if j not in used_cand]
        if missing_idx and unused_idx:
            auto_merge = self._auto_merge_pairs(sp_tracks, candidates, missing_idx, unused_idx)
        for i, sp in enumerate(sp_tracks):
            m = auto_by_origin.get(i)
            if i in auto_merge:
                j = auto_merge[i]
                tr = candidates[j]
                used_cand.add(j)
                matched_rows.append({
                    "index": i + 1,
                    "spotify": self._spotify_track_dict(sp),
                    "traktor": self._traktor_track_dict(tr),
                    "score": 1.0,
                    "title_sim": 1.0,
                    "artist_sim": 0.0,
                    "auto_merged": True,
                    "manual": False,
                })
            elif i in manual:
                tr = candidates[manual[i]]
                used_cand.add(manual[i])
                matched_rows.append({
                    "index": i + 1,
                    "spotify": self._spotify_track_dict(sp),
                    "traktor": self._traktor_track_dict(tr),
                    "score": 1.0,
                    "title_sim": 1.0,
                    "artist_sim": 1.0,
                    "manual": True,
                })
            elif m is not None:
                tr = candidates[m.traktor_index]
                used_cand.add(m.traktor_index)
                matched_rows.append({
                    "index": i + 1,
                    "spotify": self._spotify_track_dict(sp),
                    "traktor": self._traktor_track_dict(tr),
                    "score": round(m.score, 3),
                    "title_sim": round(m.title_sim, 3),
                    "artist_sim": round(m.artist_sim, 3),
                    "manual": False,
                })
            else:
                row = {"index": i + 1, "spotify": self._spotify_track_dict(sp)}
                if sp.spotify_id and sp.spotify_id in ignored_missing:
                    row["ignored"] = True
                    ignored_missing_rows.append(row)
                else:
                    missing_rows.append(row)

        extra_rows = []
        ignored_rows = []
        for j, tr in enumerate(candidates):
            if j in used_cand:
                continue
            row = self._traktor_track_dict(tr)
            if tr.key in ignored:
                row["ignored"] = True
                ignored_rows.append(row)
            else:
                extra_rows.append(row)

        total = len(sp_tracks)
        matched = len(matched_rows)
        missing = len(missing_rows)
        ignored_missing_count = len(ignored_missing_rows)
        considered = total - ignored_missing_count   # tracks that count (not ignored)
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
            "considered": considered,
            "matched": matched,
            "missing": missing,
            "coverage": round(matched / considered * 100, 1) if considered > 0 else 0.0,
            "missing_pct": round(missing / considered * 100, 1) if considered > 0 else 0.0,
            "extra_count": len(extra_rows),
            "ignored_count": len(ignored_rows),
            "ignored_missing_count": ignored_missing_count,
            "missing_rows": missing_rows,
            "ignored_missing_rows": ignored_missing_rows,
            "matched_rows": matched_rows,
            "extra_rows": extra_rows,
            "ignored_rows": ignored_rows,
            "merges": merges,
            "ignored_extras": sorted(ignored),
            "ignored_missing": sorted(ignored_missing),
        }

    def _playlist_from_cache_safe(self, playlist_id: str) -> SpotifyPlaylist | None:
        """Last known tracks for a playlist, ignoring any API error."""
        try:
            api_pl = self.spotify.fetch_playlist(playlist_id, use_cache=True)
            return self._from_api(api_pl)
        except SpotifyError:
            return None

    def _own_order(self, links: list[dict]) -> list[dict]:
        """Links in the user's saved order; unlisted ones follow in config order."""
        order = [str(o) for o in (self.cfg.get("order") or [])]
        rank = {key: n for n, key in enumerate(order)}
        return sorted(links, key=lambda l: (rank.get(self.link_key(l), len(rank)),
                                             self.link_key(l)))

    def overview(self) -> dict[str, Any]:
        self.refresh()
        links = []
        errors = []
        for link in self.cfg.get("playlists") or []:
            try:
                links.append(self.compare_link(link))
            except Exception as exc:  # noqa: BLE001 - keep the overview alive
                errors.append({"link": link, "error": f"{type(exc).__name__}: {exc}"})
        # links come back in own order; the UI sorts by the chosen sort option
        links = self._own_order(links)
        summary = {
            "playlists": len(links),
            "tracks": sum(r["total"] for r in links),
            "considered": sum(r["considered"] for r in links),
            "matched": sum(r["matched"] for r in links),
            "missing": sum(r["missing"] for r in links),
            "ignored_missing": sum(r["ignored_missing_count"] for r in links),
        }
        summary["coverage"] = round(summary["matched"] / summary["considered"] * 100, 1) if summary["considered"] else 0.0
        return {
            "links": links,
            "summary": summary,
            "errors": errors,
            "sources": self.sources_info(),
            "sort": self.cfg.get("sort") or {"key": "missing", "dir": "desc"},
            "order": [str(o) for o in (self.cfg.get("order") or [])],
            "missing_height": self.missing_height(),
        }

    # -- metadata for the pickers / settings --------------------------------
    def traktor_folders(self) -> list[dict[str, Any]]:
        """The Traktor playlist folder tree (folders -> subfolders -> playlists).

        Traktor's playlist folders are the path parts of ``TraktorPlaylist.folder``
        (``"DnB / HQ"``): the tree mirrors that hierarchy for the picker.
        """
        st = self.refresh()
        lib = st.library or TraktorLibrary(collection={})
        root: list[dict] = []
        folders: dict[tuple[str, ...], dict] = {}
        for pl in sorted(lib.playlists, key=lambda p: p.display.lower()):
            parts = tuple(p for p in (pl.folder or "").split(" / ") if p)
            parent = root
            for depth in range(len(parts)):
                key = parts[:depth + 1]
                node = folders.get(key)
                if node is None:
                    node = {"type": "folder", "name": parts[depth], "children": []}
                    folders[key] = node
                    parent.append(node)
                parent = node["children"]
            parent.append({"type": "playlist", "name": pl.name, "display": pl.display,
                           "folder": pl.folder, "tracks": len(pl.track_keys)})
        _count_folder_children(root)
        return root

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
            "traktor_tree": self.traktor_folders(),
            "missing_height": self.missing_height(),
            "command": self.cfg.get("command", "") or "",
            "commands": self.command_templates(),
            "active_command": self.active_command_name(),
            "spotify": self.spotify_auth.status(),
            "spotify_client_id": self.cfg.get("spotify_client_id", ""),
            "redirect_uri": self.redirect_uri(),
        }

    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.bound_port}/callback"

    # -- Spotify folders (from the desktop app's local storage) -------------
    def spotify_folders(self, refresh: bool = False) -> dict[str, Any]:
        """The user's real Spotify playlist folders + pinned items.

        Read from the Spotify desktop app's local LevelDB cache (the public
        Web API has no folder endpoint).  Cached in memory, re-read when the
        storage directory changes on disk or when ``refresh`` is set.
        """
        cache = getattr(self, "_folders_cache", None)
        dirs = spotify_folders.find_user_dirs()
        newest = 0.0
        for d in dirs:
            try:
                newest = max(newest, os.path.getmtime(d))
            except OSError:
                pass
        if not refresh and cache and cache.get("_mtime") == newest and newest > 0:
            return cache
        data = spotify_folders.load_folders()
        data["_mtime"] = newest
        data["summary"] = spotify_folders.summarize(data) if data.get("ok") else ""
        self._folders_cache = data
        return data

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
