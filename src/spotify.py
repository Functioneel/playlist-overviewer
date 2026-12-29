"""Spotify Web API client for the Playlist Overviewer.

Uses the Authorization Code + PKCE flow (no client secret needed, works for
desktop/loopback apps):

1. ``/authorize`` in the browser with a code challenge (S256);
2. Spotify redirects back to ``http://127.0.0.1:<port>/callback?code=...``;
3. the server swaps the code (+ code verifier) for tokens at
   ``https://accounts.spotify.com/api/token``;
4. tokens are refreshed automatically when they are close to expiry.

Only stdlib (urllib) is used.  All API reads are cached per playlist id
(``cache/spotify/<playlist_id>.json``) so a restart does not re-spend the
personal quota.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API_BASE = "https://api.spotify.com/v1"

SCOPES = "playlist-read-private playlist-read-collaborative playlist-modify-public playlist-modify-private"

# how long before expiry to refresh the access token
REFRESH_MARGIN = 120

# playlist items fields we actually need (smaller payloads, fewer quota units)
ITEM_FIELDS = (
    "items(is_local,is_playable,item(id,name,duration_ms,type,is_local,"
    "external_ids(isrc),artists(name),album(name,images(url)))),"
    "total,limit,offset,next"
)

# search result fields (tracks)
SEARCH_FIELDS = (
    "tracks(items(id,name,duration_ms,external_ids(isrc),"
    "artists(name),album(name,images(url))),limit,offset,total)"
)


class SpotifyError(Exception):
    def __init__(self, message: str, status: int | None = None,
                 reason: str | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.retry_after = retry_after


# ---------------------------------------------------------------------------
# PKCE helpers
# ---------------------------------------------------------------------------

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def make_pkce() -> tuple[str, str]:
    """Return (code_verifier, code_challenge) per RFC 7636 (S256)."""
    verifier = _b64url(secrets.token_bytes(64))  # 86 chars, within 43..128
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


# ---------------------------------------------------------------------------
# token store
# ---------------------------------------------------------------------------

@dataclass
class Tokens:
    access_token: str = ""
    refresh_token: str = ""
    expires_at: float = 0.0
    scope: str = ""
    token_type: str = "Bearer"

    @property
    def valid(self) -> bool:
        return bool(self.access_token) and time.time() < self.expires_at - REFRESH_MARGIN


class SpotifyAuth:
    """Human-in-the-loop PKCE state machine, one pending flow at a time."""

    def __init__(self, token_path: str, client_id: str = ""):
        self.token_path = token_path
        self.client_id = client_id
        self.tokens = Tokens()
        self._pending: dict[str, dict] = {}  # state -> {verifier, redirect_uri, created}
        self._lock = threading.Lock()
        self._load()

    # -- persistence --------------------------------------------------------
    def _load(self) -> None:
        if not os.path.exists(self.token_path):
            return
        try:
            with open(self.token_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.tokens = Tokens(
                access_token=str(data.get("access_token") or ""),
                refresh_token=str(data.get("refresh_token") or ""),
                expires_at=float(data.get("expires_at") or 0),
                scope=str(data.get("scope") or ""),
                token_type=str(data.get("token_type") or "Bearer"),
            )
        except (OSError, json.JSONDecodeError, ValueError):
            self.tokens = Tokens()

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.token_path) or ".", exist_ok=True)
        tmp = self.token_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({
                "access_token": self.tokens.access_token,
                "refresh_token": self.tokens.refresh_token,
                "expires_at": self.tokens.expires_at,
                "scope": self.tokens.scope,
                "token_type": self.tokens.token_type,
            }, fh, indent=2)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.token_path)

    # -- flow ----------------------------------------------------------------
    def authorized(self) -> bool:
        return bool(self.tokens.access_token or self.tokens.refresh_token)

    def status(self) -> dict:
        return {
            "connected": self.authorized(),
            "scope": self.tokens.scope,
            "expires_at": self.tokens.expires_at,
            "has_refresh": bool(self.tokens.refresh_token),
            "client_id_configured": bool(self.client_id),
        }

    def start(self, redirect_uri: str) -> str:
        """Begin a PKCE authorization; returns the URL to open in a browser."""
        if not self.client_id:
            raise SpotifyError("No Spotify client id configured (config spotify_client_id or SPOTIFY_CLIENT_ID)")
        verifier, challenge = make_pkce()
        state = secrets.token_urlsafe(24)
        with self._lock:
            # forget old pending flows (> 10 min)
            now = time.time()
            self._pending = {k: v for k, v in self._pending.items() if now - v["created"] < 600}
            self._pending[state] = {"verifier": verifier, "redirect_uri": redirect_uri, "created": now}
        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": SCOPES,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        }
        return AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)

    def handle_callback(self, code: str, state: str) -> None:
        """Finish the PKCE flow with the code Spotify redirected back with."""
        with self._lock:
            pending = self._pending.pop(state, None)
        if pending is None:
            raise SpotifyError("Unknown or expired authorization state — click Connect again")
        data = self._post_token({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": pending["redirect_uri"],
            "client_id": self.client_id,
            "code_verifier": pending["verifier"],
        })
        self._store_token_response(data)

    # -- token endpoint ------------------------------------------------------
    def _post_token(self, form: dict) -> dict:
        req = urllib.request.Request(
            TOKEN_URL,
            data=urllib.parse.urlencode(form).encode("ascii"),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                err = json.loads(raw)
            except json.JSONDecodeError:
                err = {}
            message = err.get("error_description") or err.get("error") or raw[:200]
            code = err.get("error")
            raise SpotifyError(f"Spotify token error: {code} — {message}", status=exc.code, reason=code) from None
        except urllib.error.URLError as exc:
            raise SpotifyError(f"Spotify token endpoint unreachable: {exc.reason}") from None

    def _store_token_response(self, data: dict) -> None:
        self.tokens.access_token = str(data.get("access_token") or self.tokens.access_token)
        # a refresh response may omit refresh_token: keep the old one then
        if data.get("refresh_token"):
            self.tokens.refresh_token = str(data["refresh_token"])
        self.tokens.scope = str(data.get("scope") or self.tokens.scope)
        self.tokens.token_type = str(data.get("token_type") or "Bearer")
        expires_in = float(data.get("expires_in") or 3600)
        self.tokens.expires_at = time.time() + expires_in
        self._save()

    def refresh(self) -> str:
        """Get a fresh access token (refresh flow).  Returns the token."""
        if not self.tokens.refresh_token:
            raise SpotifyError("Not connected to Spotify (no refresh token) — authorize again")
        try:
            data = self._post_token({
                "grant_type": "refresh_token",
                "refresh_token": self.tokens.refresh_token,
                "client_id": self.client_id,
            })
        except SpotifyError as exc:
            if exc.reason == "invalid_grant":
                # refresh token expired / revoked: force re-authorization
                self.tokens = Tokens()
                self._save()
                raise SpotifyError("Spotify session expired — click Connect to sign in again",
                                   status=401, reason="invalid_grant") from None
            raise
        self._store_token_response(data)
        return self.tokens.access_token

    def access_token(self, force_refresh: bool = False) -> str:
        if not force_refresh and self.tokens.valid:
            return self.tokens.access_token
        if self.tokens.refresh_token:
            return self.refresh()
        if self.tokens.access_token and time.time() < self.tokens.expires_at:
            return self.tokens.access_token
        raise SpotifyError("Not connected to Spotify — click Connect to sign in", status=401)

    def disconnect(self) -> None:
        self.tokens = Tokens()
        try:
            if os.path.exists(self.token_path):
                os.remove(self.token_path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# API client
# ---------------------------------------------------------------------------

@dataclass
class SpotifyPlaylist:
    id: str
    name: str
    owner: str = ""
    total: int = 0
    tracks: list[dict] = field(default_factory=list)  # {title, artist, album, isrc, spotify_id, duration_ms}
    fetched_at: float = 0.0
    image: str = ""


class SpotifyClient:
    def __init__(self, auth: SpotifyAuth, cache_dir: str):
        self.auth = auth
        self.cache_dir = cache_dir

    # -- low-level request with retry / 401 refresh ---------------------------
    def _request(self, path_or_url: str, params: dict | None = None,
                 max_retries: int = 3, method: str = "GET",
                 body: dict | None = None) -> dict:
        url = path_or_url if path_or_url.startswith("http") else API_BASE + path_or_url
        if params:
            sep = "&" if "?" in url else "?"
            url += sep + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})

        refreshed = False
        attempt = 0
        while True:
            token = self.auth.access_token(force_refresh=refreshed)
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, headers=headers, data=data, method=method)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")
                try:
                    err = json.loads(body).get("error") or {}
                except json.JSONDecodeError:
                    err = {}
                reason = err.get("reason") or err.get("message")
                if exc.code == 401 and not refreshed:
                    refreshed = True
                    continue
                if exc.code == 429:
                    retry_after = _parse_retry_after(exc.headers.get("Retry-After"))
                    if err.get("reason") == "QUOTA_EXCEEDED":
                        raise SpotifyError(
                            "Spotify quota exceeded — wait a while before refreshing playlists again",
                            status=429, reason="QUOTA_EXCEEDED", retry_after=retry_after)
                    if attempt < max_retries:
                        attempt += 1
                        time.sleep(retry_after if retry_after is not None else 1.0)
                        continue
                    raise SpotifyError(
                        f"Spotify rate limited (429) after {attempt} retries",
                        status=429, reason=None, retry_after=retry_after)
                message = err.get("message") or body[:200] or f"HTTP {exc.code}"
                raise SpotifyError(f"Spotify API error {exc.code}: {message}",
                                   status=exc.code, reason=reason) from None
            except urllib.error.URLError as exc:
                raise SpotifyError(f"Spotify API unreachable: {exc.reason}") from None

    # -- me / playlists -------------------------------------------------------
    def me(self) -> dict:
        return self._request("/me")

    def list_playlists(self, max_items: int = 5000) -> list[dict]:
        """All playlists the user owns or follows (paginated, 50 per page)."""
        out: list[dict] = []
        url: str | None = "/me/playlists"
        params: dict | None = {"limit": 50, "offset": 0}
        while url and len(out) < max_items:
            page = self._request(url, params)
            params = None
            for item in page.get("items") or []:
                if not item:
                    continue
                out.append({
                    "id": item.get("id") or "",
                    "name": item.get("name") or "(unnamed)",
                    "owner": ((item.get("owner") or {}).get("display_name")
                              or (item.get("owner") or {}).get("id") or ""),
                    "total": ((item.get("items") or {}).get("total")
                              or (item.get("tracks") or {}).get("total") or 0),
                    "image": ((item.get("images") or [{}])[0] or {}).get("url") or "",
                    "public": item.get("public"),
                })
                if len(out) >= max_items:
                    break
            url = page.get("next")
            if url:
                # next is an absolute URL: drop params and pass raw
                url = url if url.startswith("https://api.spotify.com") else None
        return out

    # -- playlist items -------------------------------------------------------
    def fetch_playlist(self, playlist_id: str, use_cache: bool = True) -> SpotifyPlaylist:
        """Return playlist metadata + all items.

        With ``use_cache`` the on-disk snapshot is returned when it exists
        (works offline, no API calls); otherwise the API is hit and the
        snapshot is rewritten.
        """
        cache_file = os.path.join(self.cache_dir, f"{_safe(playlist_id)}.json")
        if use_cache and os.path.exists(cache_file):
            try:
                with open(cache_file, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                return SpotifyPlaylist(
                    id=playlist_id, name=data.get("name") or playlist_id,
                    owner=data.get("owner") or "", total=int(data.get("total") or 0),
                    tracks=data.get("tracks") or [], fetched_at=float(data.get("fetched_at") or 0),
                    image=data.get("image") or "",
                )
            except (OSError, json.JSONDecodeError, ValueError):
                pass

        return self._fetch_and_cache(playlist_id)

    def _fetch_and_cache(self, playlist_id: str) -> SpotifyPlaylist:
        # metadata first (items omitted or partial for non-owned playlists, so we
        # then page through /items separately)
        meta = self._request(f"/playlists/{playlist_id}", {"fields": "id,name,owner(display_name),images,items(total)"})
        name = meta.get("name") or playlist_id
        owner = ((meta.get("owner") or {}).get("display_name")) or ""
        images = meta.get("images") or []
        image = (images[0].get("url") if images else "") or ""

        tracks: list[dict] = []
        total = 0
        offset = 0
        limit = 100
        while True:
            page = self._request(
                f"/playlists/{playlist_id}/items",
                {"limit": limit, "offset": offset, "fields": ITEM_FIELDS},
            )
            total = int(page.get("total") or total)
            for entry in page.get("items") or []:
                if entry is None:
                    continue
                item = entry.get("item") or entry.get("track")
                if not isinstance(item, dict):
                    continue  # unavailable track / null item
                if entry.get("is_local") or item.get("is_local"):
                    continue  # local files cannot be matched to a real Spotify track
                if item.get("type") not in (None, "track"):
                    continue  # podcast episodes etc.
                artist_names = [
                    (a.get("name") or "").strip()
                    for a in (item.get("artists") or []) if isinstance(a, dict) and a.get("name")
                ]
                artists = ", ".join(artist_names)
                album_obj = item.get("album") or {}
                album = album_obj.get("name") or ""
                tracks.append({
                    "title": item.get("name") or "",
                    "artist": artists,
                    "artists": artist_names,
                    "album": album,
                    "isrc": ((item.get("external_ids") or {}).get("isrc")) or "",
                    "spotify_id": item.get("id") or "",
                    "duration_ms": int(item.get("duration_ms") or 0),
                    "image": _image_url(album_obj),
                })
            nxt = page.get("next")
            offset += len(page.get("items") or [])
            if not nxt or not (page.get("items") or []) or offset >= total:
                break
        pl = SpotifyPlaylist(id=playlist_id, name=name, owner=owner, total=total or len(tracks),
                             tracks=tracks, fetched_at=time.time(), image=image)
        self._write_cache(cache_file_for(self.cache_dir, playlist_id), pl)
        return pl

    def _write_cache(self, path: str, pl: SpotifyPlaylist) -> None:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({
                    "id": pl.id, "name": pl.name, "owner": pl.owner, "total": pl.total,
                    "tracks": pl.tracks, "fetched_at": pl.fetched_at, "image": pl.image,
                }, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError:
            pass

    def invalidate(self, playlist_id: str) -> None:
        try:
            os.remove(cache_file_for(self.cache_dir, playlist_id))
        except OSError:
            pass

    # -- search ---------------------------------------------------------------
    def search_tracks(self, query: str, limit: int = 10) -> list[dict]:
        """Search the Spotify catalog for tracks matching ``query``."""
        if not query or not query.strip():
            return []
        page = self._request("/search", {
            "q": query[:250],
            "type": "track",
            "limit": max(1, min(10, limit)),
            "fields": SEARCH_FIELDS,
        })
        out: list[dict] = []
        for item in ((page.get("tracks") or {}).get("items") or []):
            if not isinstance(item, dict):
                continue
            album_obj = item.get("album") or {}
            artist_names = [
                (a.get("name") or "").strip()
                for a in (item.get("artists") or []) if isinstance(a, dict) and a.get("name")
            ]
            out.append({
                "title": item.get("name") or "",
                "artist": ", ".join(artist_names),
                "artists": artist_names,
                "album": album_obj.get("name") or "",
                "isrc": ((item.get("external_ids") or {}).get("isrc")) or "",
                "spotify_id": item.get("id") or "",
                "uri": item.get("uri") or "",
                "duration_ms": int(item.get("duration_ms") or 0),
                "image": _image_url(album_obj),
            })
        return out

    # -- playlist writes ------------------------------------------------------
    def add_tracks_to_playlist(self, playlist_id: str, uris: list[str],
                               position: int | None = None) -> str:
        """Append (or insert at ``position``) track URIs; returns snapshot_id."""
        uris = [u for u in uris if u]
        snapshot = ""
        for start in range(0, len(uris), 100):  # API max 100 per request
            body: dict = {"uris": uris[start:start + 100]}
            if position is not None and start == 0:
                body["position"] = int(position)
            res = self._request(f"/playlists/{playlist_id}/items", method="POST", body=body)
            snapshot = res.get("snapshot_id") or snapshot
        return snapshot

    def remove_tracks_from_playlist(self, playlist_id: str, uris: list[str],
                                    snapshot_id: str = "") -> str:
        """Remove tracks by URI; returns snapshot_id."""
        uris = [u for u in uris if u]
        snapshot = ""
        for start in range(0, len(uris), 100):
            body: dict = {"items": [{"uri": u} for u in uris[start:start + 100]]}
            if snapshot_id:
                body["snapshot_id"] = snapshot_id
            res = self._request(f"/playlists/{playlist_id}/items", method="DELETE", body=body)
            snapshot = res.get("snapshot_id") or snapshot
        return snapshot


def cache_file_for(cache_dir: str, playlist_id: str) -> str:
    return os.path.join(cache_dir, f"{_safe(playlist_id)}.json")


def _image_url(album: dict) -> str:
    """Best (largest) image URL from an album object, if any."""
    images = album.get("images") if isinstance(album, dict) else None
    if not images:
        return ""
    for img in images:
        if isinstance(img, dict) and img.get("url"):
            return str(img["url"])
    return ""


def _safe(value: str) -> str:
    return "".join(c for c in value if c.isalnum() or c in "-_")[:80] or "playlist"


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None
