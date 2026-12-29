"""Mock-based tests for the Spotify Web API client (no network, no credentials)."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import spotify  # noqa: E402
from app import parse_playlist_id  # noqa: E402


class FakeResponse:
    def __init__(self, payload, status=200, headers=None):
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status
        self.headers = headers or {}

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeSpotify:
    """Routes token + API calls to in-memory data."""

    def __init__(self):
        self.calls = []
        self.token_requests = []
        self.playlists = {
            "plA": {
                "name": "Big List",
                "owner": {"display_name": "Owner"},
                "images": [{"url": "https://img/1.jpg"}],
                "items": {"total": 3},
            },
            "plB": {
                "name": "Second",
                "owner": {"display_name": "Owner"},
                "images": [],
                "items": {"total": 0},
            },
        }
        self.items = {
            "plA": [
                {"is_local": False, "item": {"id": "sp1", "name": "Alpha", "duration_ms": 226000,
                                             "type": "track", "external_ids": {"isrc": "AAAA1111111"},
                                             "artists": [{"name": "Artist A"}],
                                             "album": {"name": "Alpha"}}},
                {"is_local": False, "item": {"id": "sp2", "name": "Beta", "duration_ms": 235000,
                                             "type": "track", "external_ids": {"isrc": "BBBB2222222"},
                                             "artists": [{"name": "Artist C"}, {"name": "Artist D"}],
                                             "album": {"name": "Album 2"}}},
                {"is_local": True, "item": {"id": None, "name": "local file", "duration_ms": 0,
                                            "type": "track", "artists": [], "album": {}}},
                {"is_local": False, "item": {"id": "sp3", "name": "Lost Track", "duration_ms": 200000,
                                             "type": "track", "external_ids": {"isrc": "X"},
                                             "artists": [{"name": "Artist Z"}],
                                             "album": {"name": "Album 3"}}},
            ],
            "plB": [],
        }
        self.me_playlists = [
            {"id": "plA", "name": "Big List", "owner": {"display_name": "Owner"},
             "items": {"total": 3}, "images": [{"url": "https://img/1.jpg"}]},
            {"id": "plB", "name": "Second", "owner": {"display_name": "Owner"},
             "items": {"total": 0}, "images": []},
        ]
        self.fail_429_once = False
        self.fail_quota = False
        self.expire_next = False
        # search catalog: [track dict] with id/name/duration_ms/artists/album
        self.catalog = [
            {"id": "cat1", "name": "Lost Track", "duration_ms": 200000,
             "external_ids": {"isrc": "ZZZZ9999999"},
             "artists": [{"name": "Artist Z"}], "album": {"name": "Album 3", "images": [{"url": "https://img/cat1.jpg"}]}},
            {"id": "cat2", "name": "Lost Track (Remix)", "duration_ms": 215000,
             "external_ids": {"isrc": "YYYY8888888"},
             "artists": [{"name": "Artist Z"}, {"name": "Artist Q"}],
             "album": {"name": "Remixes", "images": []}},
            {"id": "cat3", "name": "Something Else", "duration_ms": 180000,
             "external_ids": {"isrc": "XXXX7777777"},
             "artists": [{"name": "Different Artist"}], "album": {"name": "Other", "images": []}},
        ]
        self.writes = []          # (method, path, body)
        self.snapshot = 0

    def urlopen(self, req, timeout=30):
        url = req.full_url if hasattr(req, "full_url") else req
        method = (req.get_method() if hasattr(req, "get_method") else "GET") or "GET"
        self.calls.append(url)
        if "accounts.spotify.com/api/token" in url:
            body = urllib.parse.parse_qs(req.data.decode("ascii")) if getattr(req, "data", None) else {}
            self.token_requests.append({k: v[0] for k, v in body.items()})
            grant = (body.get("grant_type") or [""])[0]
            if grant == "authorization_code":
                return FakeResponse({"access_token": "AT1", "refresh_token": "RT1",
                                     "expires_in": 3600, "scope": spotify.SCOPES, "token_type": "Bearer"})
            if grant == "refresh_token":
                return FakeResponse({"access_token": "AT2", "refresh_token": "RT2",
                                     "expires_in": 3600, "scope": spotify.SCOPES, "token_type": "Bearer"})
            return FakeResponse({"error": "invalid_request"}, 400)
        assert "api.spotify.com/v1" in url, url
        auth = req.get_header("Authorization") if hasattr(req, "get_header") else ""
        if self.expire_next:
            self.expire_next = False
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":{"status":401,"message":"expired"}}'))
        if self.fail_quota:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests",
                                         {"Retry-After": "600"},
                                         io.BytesIO(b'{"error":{"status":429,"message":"Too many requests","reason":"QUOTA_EXCEEDED"}}'))
        if self.fail_429_once:
            self.fail_429_once = False
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {"Retry-After": "0"},
                                         io.BytesIO(b'{"error":{"status":429,"message":"Too many requests"}}'))
        parsed = urllib.parse.urlparse(url)
        path = parsed.path[len("/v1"):]
        q = urllib.parse.parse_qs(parsed.query)
        if path == "/me/playlists":
            return FakeResponse({"items": self.me_playlists, "next": None, "total": len(self.me_playlists)})
        if path == "/search":
            query = (q.get("q") or [""])[0].lower()
            words = [w for w in query.replace("-", " ").split() if w]
            hits = [t for t in self.catalog
                    if not words or any(w in (t["name"] + " " + " ".join(a["name"] for a in t["artists"])).lower() for w in words)]
            hits = [dict(t, id=t["id"], uri="spotify:track:" + t["id"], type="track", is_local=False) for t in hits]
            return FakeResponse({"tracks": {"items": hits, "total": len(hits), "limit": 10, "offset": 0}})
        if path.startswith("/playlists/"):
            parts = path.split("/")
            pid = parts[2]
            if pid not in self.playlists:
                raise urllib.error.HTTPError(url, 404, "Not Found", {},
                                             io.BytesIO(b'{"error":{"status":404,"message":"Not found"}}'))
            if len(parts) == 4 and parts[3] == "items" and method in ("POST", "DELETE"):
                return self._playlist_write(url, pid, method, req)
            if len(parts) == 3:
                pl = dict(self.playlists[pid])
                pl["id"] = pid
                return FakeResponse(pl)
            if parts[3] == "items":
                pl = self.items[pid]
                return FakeResponse({"items": pl, "total": len(pl), "limit": 100, "offset": 0, "next": None})
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"{}"))

    def _playlist_write(self, url, pid, method, req):
        try:
            body = json.loads((req.data or b"{}").decode("utf-8"))
        except (ValueError, AttributeError):
            body = {}
        self.writes.append((method, pid, body))
        self.snapshot += 1
        if method == "POST":
            for uri in body.get("uris") or []:
                track_id = uri.split(":")[-1]
                src = next((t for t in self.catalog if t["id"] == track_id), None)
                if src is None:
                    raise urllib.error.HTTPError(url, 400, "Bad Request", {},
                                                 io.BytesIO(b'{"error":{"status":400,"message":"Invalid track uri"}}'))
                self.items[pid].append({"is_local": False, "item": dict(src)})
            return FakeResponse({"snapshot_id": f"snap{self.snapshot}"}, 201)
        # DELETE: remove by uri
        items = self.items[pid]
        uris = {i.get("uri") for i in (body.get("items") or []) if isinstance(i, dict)}
        if uris:
            self.items[pid] = [it for it in items if ("spotify:track:" + str((it.get("item") or {}).get("id"))) not in uris]
        return FakeResponse({"snapshot_id": f"snap{self.snapshot}"})


class SpotifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="po-test-")
        self.token_path = os.path.join(self.tmp, "token.json")
        self.cache_dir = os.path.join(self.tmp, "cache")
        self.fake = FakeSpotify()
        self._orig_urlopen = spotify.urllib.request.urlopen
        spotify.urllib.request.urlopen = self.fake.urlopen
        self.auth = spotify.SpotifyAuth(self.token_path, "cid123")
        self.client = spotify.SpotifyClient(self.auth, self.cache_dir)

    def tearDown(self):
        spotify.urllib.request.urlopen = self._orig_urlopen

    # -- PKCE ---------------------------------------------------------------
    def test_pkce_pair_is_valid(self):
        v, c = spotify.make_pkce()
        self.assertTrue(43 <= len(v) <= 128)
        self.assertEqual(len(c), 43)
        self.assertNotEqual(v, c)
        # verifier is url-safe base64 without padding
        for ch in v + c:
            self.assertIn(ch, "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")

    def test_start_builds_authorize_url(self):
        url = self.auth.start("http://127.0.0.1:5173/callback")
        self.assertTrue(url.startswith("https://accounts.spotify.com/authorize?"))
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual(q["client_id"][0], "cid123")
        self.assertEqual(q["response_type"][0], "code")
        self.assertEqual(q["redirect_uri"][0], "http://127.0.0.1:5173/callback")
        self.assertEqual(q["code_challenge_method"][0], "S256")
        self.assertTrue(q["scope"][0].startswith("playlist-read-private"))
        self.assertIn("state", q)

    def test_start_without_client_id(self):
        self.auth.client_id = ""
        with self.assertRaises(spotify.SpotifyError):
            self.auth.start("http://127.0.0.1:5173/callback")

    def test_callback_exchanges_code_and_stores_tokens(self):
        url = self.auth.start("http://127.0.0.1:5173/callback")
        state = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["state"][0]
        self.auth.handle_callback("code123", state)
        self.assertTrue(self.auth.authorized())
        self.assertEqual(self.auth.tokens.access_token, "AT1")
        self.assertEqual(self.auth.tokens.refresh_token, "RT1")
        self.assertTrue(os.path.exists(self.token_path))
        req = self.fake.token_requests[-1]
        self.assertEqual(req["grant_type"], "authorization_code")
        self.assertEqual(req["code"], "code123")
        self.assertEqual(req["redirect_uri"], "http://127.0.0.1:5173/callback")
        self.assertEqual(req["client_id"], "cid123")
        self.assertTrue(req.get("code_verifier"))
        # persisted tokens reload in a new instance
        again = spotify.SpotifyAuth(self.token_path, "cid123")
        self.assertTrue(again.authorized())
        self.assertEqual(again.tokens.refresh_token, "RT1")

    def test_callback_rejects_unknown_state(self):
        self.auth.start("http://127.0.0.1:5173/callback")
        with self.assertRaises(spotify.SpotifyError):
            self.auth.handle_callback("code123", "wrong-state")

    # -- tokens ---------------------------------------------------------------
    def _authorize(self):
        url = self.auth.start("http://127.0.0.1:5173/callback")
        state = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["state"][0]
        self.auth.handle_callback("code123", state)

    def test_refresh_when_expired(self):
        self._authorize()
        self.auth.tokens.expires_at = 0  # force expiry
        token = self.auth.access_token()
        self.assertEqual(token, "AT2")
        req = self.fake.token_requests[-1]
        self.assertEqual(req["grant_type"], "refresh_token")
        self.assertEqual(req["refresh_token"], "RT1")
        self.assertEqual(req["client_id"], "cid123")
        # rotated refresh token is stored
        self.assertEqual(self.auth.tokens.refresh_token, "RT2")

    def test_refresh_invalid_grant_clears_session(self):
        self._authorize()
        self.auth.tokens.expires_at = 0

        def bad(req, timeout=30):
            if "accounts.spotify.com" in req.full_url:
                raise urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request", {},
                    io.BytesIO(b'{"error":"invalid_grant","error_description":"Refresh token revoked"}'))
            return self.fake.urlopen(req, timeout)

        spotify.urllib.request.urlopen = bad
        with self.assertRaises(spotify.SpotifyError) as ctx:
            self.auth.access_token()
        self.assertEqual(ctx.exception.reason, "invalid_grant")
        self.assertFalse(self.auth.authorized())

    def test_not_connected_raises(self):
        with self.assertRaises(spotify.SpotifyError):
            self.auth.access_token()

    # -- API ------------------------------------------------------------------
    def test_list_playlists(self):
        self._authorize()
        pls = self.client.list_playlists()
        self.assertEqual([p["id"] for p in pls], ["plA", "plB"])
        self.assertEqual(pls[0]["name"], "Big List")
        self.assertEqual(pls[0]["total"], 3)
        self.assertEqual(pls[0]["owner"], "Owner")

    def test_fetch_playlist_parses_items(self):
        self._authorize()
        pl = self.client.fetch_playlist("plA", use_cache=False)
        self.assertEqual(pl.name, "Big List")
        # the API's item total includes the local file (4); tracks list skips it (3)
        self.assertEqual(pl.total, 4)
        self.assertEqual(len(pl.tracks), 3)
        self.assertEqual([t["title"] for t in pl.tracks], ["Alpha", "Beta", "Lost Track"])
        self.assertEqual(pl.tracks[0]["artist"], "Artist A")
        self.assertEqual(pl.tracks[0]["isrc"], "AAAA1111111")
        self.assertEqual(pl.tracks[0]["duration_ms"], 226000)
        self.assertEqual(pl.tracks[1]["artist"], "Artist C, Artist D")
        self.assertEqual(pl.tracks[1]["album"], "Album 2")
        self.assertEqual(pl.tracks[0]["spotify_id"], "sp1")

    def test_fetch_playlist_uses_cache_until_invalidated(self):
        self._authorize()
        self.client.fetch_playlist("plA", use_cache=False)
        n_api = sum(1 for c in self.fake.calls if "/items" in c)
        pl = self.client.fetch_playlist("plA", use_cache=True)  # cache hit: no new call
        self.assertEqual(len(pl.tracks), 3)
        self.assertEqual(n_api, sum(1 for c in self.fake.calls if "/items" in c))
        # invalidate -> API again
        self.client.invalidate("plA")
        self.client.fetch_playlist("plA", use_cache=True)
        self.assertEqual(n_api + 1, sum(1 for c in self.fake.calls if "/items" in c))

    def test_fetch_playlist_paginates(self):
        self._authorize()
        # make 150 fake items: API limit is 100 per page
        many = [{"is_local": False, "item": {"id": f"x{i}", "name": f"Track {i}", "duration_ms": 1000,
                                             "type": "track", "external_ids": {"isrc": ""},
                                             "artists": [{"name": "A"}], "album": {"name": "B"}}}
                for i in range(150)]
        self.fake.items["plA"] = many

        pages = {"n": 0}

        def paged(req, timeout=30):
            if "accounts.spotify.com" in req.full_url:
                return self.fake.urlopen(req, timeout)
            parsed = urllib.parse.urlparse(req.full_url)
            q = urllib.parse.parse_qs(parsed.query)
            if parsed.path.endswith("/items"):
                pages["n"] += 1
                offset = int(q.get("offset", ["0"])[0])
                limit = int(q.get("limit", ["100"])[0])
                chunk = many[offset:offset + limit]
                nxt = f"https://api.spotify.com/v1/playlists/plA/items?limit={limit}&offset={offset + limit}" if offset + limit < len(many) else None
                return FakeResponse({"items": chunk, "total": len(many), "limit": limit,
                                     "offset": offset, "next": nxt})
            return self.fake.urlopen(req, timeout)

        spotify.urllib.request.urlopen = paged
        pl = self.client.fetch_playlist("plA", use_cache=False)
        self.assertEqual(len(pl.tracks), 150)
        self.assertEqual(pages["n"], 2)
        self.assertEqual(pl.tracks[-1]["title"], "Track 149")
        self.assertEqual(pl.total, 150)

    def test_429_retries_then_succeeds(self):
        self._authorize()
        self.fake.fail_429_once = True
        pl = self.client.fetch_playlist("plA", use_cache=False)
        self.assertEqual(len(pl.tracks), 3)

    def test_quota_exceeded_is_not_retried(self):
        self._authorize()
        self.fake.fail_quota = True
        before = len(self.fake.calls)
        with self.assertRaises(spotify.SpotifyError) as ctx:
            self.client.fetch_playlist("plA", use_cache=False)
        self.assertEqual(ctx.exception.reason, "QUOTA_EXCEEDED")
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(ctx.exception.retry_after, 600.0)
        # only the metadata request was attempted (no retries)
        self.assertEqual(len(self.fake.calls) - before, 1)

    def test_401_refreshes_token_once_and_retries(self):
        self._authorize()
        self.fake.expire_next = True
        pl = self.client.fetch_playlist("plA", use_cache=False)
        self.assertEqual(pl.name, "Big List")
        self.assertTrue(any(r.get("grant_type") == "refresh_token" for r in self.fake.token_requests))

    def test_playlist_404_raises(self):
        self._authorize()
        with self.assertRaises(spotify.SpotifyError) as ctx:
            self.client.fetch_playlist("nope", use_cache=False)
        self.assertEqual(ctx.exception.status, 404)

    def test_search_tracks(self):
        self._authorize()
        res = self.client.search_tracks("Lost Track")
        self.assertEqual([r["spotify_id"] for r in res], ["cat1", "cat2"])
        self.assertEqual(res[0]["title"], "Lost Track")
        self.assertEqual(res[0]["artist"], "Artist Z")
        self.assertEqual(res[0]["image"], "https://img/cat1.jpg")
        self.assertEqual(res[1]["artist"], "Artist Z, Artist Q")
        self.assertEqual(res[0]["uri"], "spotify:track:cat1")
        # empty query -> no API call
        before = len(self.fake.calls)
        self.assertEqual(self.client.search_tracks("   "), [])
        self.assertEqual(len(self.fake.calls), before)

    def test_album_image_in_items(self):
        self._authorize()
        pl = self.client.fetch_playlist("plA", use_cache=False)
        # fake items have no album images -> empty strings, key still present
        self.assertIn("image", pl.tracks[0])

    def test_add_tracks_to_playlist(self):
        self._authorize()
        snap = self.client.add_tracks_to_playlist("plA", ["spotify:track:cat2"])
        self.assertTrue(snap.startswith("snap"))
        self.assertEqual(self.fake.writes[-1][0], "POST")
        self.assertEqual(self.fake.writes[-1][2]["uris"], ["spotify:track:cat2"])
        # the playlist now contains the added track
        fresh = self.client.fetch_playlist("plA", use_cache=False)
        self.assertIn("cat2", [t["spotify_id"] for t in fresh.tracks])

    def test_add_tracks_respects_api_batch_limit(self):
        self._authorize()
        uris = [f"spotify:track:cat1" for _ in range(150)]
        self.client.add_tracks_to_playlist("plA", uris)
        posts = [w for w in self.fake.writes if w[0] == "POST"]
        self.assertEqual([len(p[2]["uris"]) for p in posts], [100, 50])

    def test_remove_tracks_from_playlist(self):
        self._authorize()
        self.client.remove_tracks_from_playlist("plA", ["spotify:track:sp2"])
        self.assertEqual(self.fake.writes[-1][0], "DELETE")
        self.assertEqual(self.fake.writes[-1][2]["items"], [{"uri": "spotify:track:sp2"}])
        fresh = self.client.fetch_playlist("plA", use_cache=False)
        self.assertNotIn("sp2", [t["spotify_id"] for t in fresh.tracks])

    def test_add_track_error_reports_permission(self):
        self._authorize()

        def forbidden(req, timeout=30):
            if "api.spotify.com" in req.full_url and req.get_method() == "POST":
                raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {},
                                             io.BytesIO(b'{"error":{"status":403,"message":"Permissions missing for this action"}}'))
            return self.fake.urlopen(req, timeout)
        spotify.urllib.request.urlopen = forbidden
        with self.assertRaises(spotify.SpotifyError) as ctx:
            self.client.add_tracks_to_playlist("plA", ["spotify:track:cat1"])
        self.assertEqual(ctx.exception.status, 403)

    def test_scopes_include_modify(self):
        self.assertIn("playlist-modify-private", spotify.SCOPES)
        self.assertIn("playlist-modify-public", spotify.SCOPES)

    def test_parse_playlist_id(self):
        pid = "abcdefghijklmnopqrstuv12"
        for text in [
            pid,
            f"https://open.spotify.com/playlist/{pid}?si=abc",
            f"https://open.spotify.com/intl-en/playlist/{pid}",
            f"spotify:playlist:{pid}",
            f"  https://open.spotify.com/playlist/{pid}  ",
        ]:
            with self.subTest(text=text):
                self.assertEqual(parse_playlist_id(text), pid)
        self.assertEqual(parse_playlist_id("not a playlist"), "")
        self.assertEqual(parse_playlist_id("https://open.spotify.com/album/abc"), "")
        self.assertEqual(parse_playlist_id(""), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
