"""End-to-end API tests: run the real HTTP server on an ephemeral port with a
mocked Spotify API (no network, no credentials), and exercise the endpoints."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
for p in (SRC, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import app as app_mod  # noqa: E402
import server as server_mod  # noqa: E402
import spotify as spotify_mod  # noqa: E402
from test_spotify import FakeSpotify  # noqa: E402

# The mock patches urllib.request.urlopen globally, so the test's own HTTP
# client to the local server must use a saved reference to the real one.
_REAL_URLOPEN = urllib.request.urlopen


def _local_open(req, timeout=10):
    return _REAL_URLOPEN(req, timeout=timeout)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="po-server-")
        self.nml = os.path.join(self.tmp, "collection.nml")
        from fixtures import NML
        with open(self.nml, "w", encoding="utf-8") as fh:
            fh.write(NML)
        self.cfg_path = os.path.join(self.tmp, "config.json")
        self.fake = FakeSpotify()
        self._orig_urlopen = spotify_mod.urllib.request.urlopen
        spotify_mod.urllib.request.urlopen = self.fake.urlopen

        # point the app's token/cache at the temp dir
        self._orig_token = app_mod.TOKEN_PATH
        self._orig_cache = app_mod.CACHE_DIR
        app_mod.TOKEN_PATH = os.path.join(self.tmp, "token.json")
        app_mod.CACHE_DIR = os.path.join(self.tmp, "cache")

        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"port": 0, "traktor_nml": self.nml.replace("\\", "/"),
                       "spotify_client_id": "cid123", "playlists": []}, fh)

        self.httpd = server_mod.make_server(0, self.cfg_path)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        spotify_mod.urllib.request.urlopen = self._orig_urlopen
        app_mod.TOKEN_PATH = self._orig_token
        app_mod.CACHE_DIR = self._orig_cache

    # -- helpers ------------------------------------------------------------
    def get(self, path):
        with _local_open(self.base + path) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    def post(self, path, body=None):
        req = urllib.request.Request(self.base + path, data=json.dumps(body or {}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with _local_open(req) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def raw(self, path):
        with _local_open(self.base + path) as r:
            return r.status, r.read().decode("utf-8", "replace"), r.headers.get("Content-Type", "")

    # -- tests --------------------------------------------------------------
    def test_static_ui(self):
        status, body, ctype = self.raw("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn("Playlist Overviewer", body)
        status, js, ctype = self.raw("/app.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", ctype)
        status, css, ctype = self.raw("/style.css")
        self.assertEqual(status, 200)

    def test_state_endpoint(self):
        status, st = self.get("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(st["collection_tracks"], 6)
        self.assertEqual(st["traktor_error"], "")
        self.assertTrue(st["traktor_loaded"])
        displays = [p["display"] for p in st["playlists"]]
        self.assertIn("Genre / Big List", displays)
        self.assertFalse(st["spotify"]["connected"])
        self.assertTrue(st["spotify_client_id"])
        self.assertTrue(st["redirect_uri"].endswith("/callback"))

    def test_overview_empty(self):
        status, ov = self.get("/api/overview")
        self.assertEqual(status, 200)
        self.assertEqual(ov["links"], [])
        self.assertEqual(ov["summary"]["playlists"], 0)

    def test_auth_flow_via_http(self):
        # 1. start: authorize url includes the server's registered redirect uri
        status, res = self.post("/api/spotify/auth/start")
        self.assertEqual(status, 200)
        self.assertTrue(res["ok"])
        url = res["authorize_url"]
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual(q["redirect_uri"][0], self.base + "/callback")
        self.assertEqual(q["client_id"][0], "cid123")

        # 2. simulate Spotify redirecting back with a code
        state = q["state"][0]
        status, body, ctype = self.raw("/callback?code=abc&state=" + urllib.parse.quote(state))
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn("Spotify connected", body)

        # 3. connected state is now reported
        status, st = self.get("/api/state")
        self.assertTrue(st["spotify"]["connected"])

        # 4. playlists can be listed
        status, pls = self.get("/api/spotify/playlists")
        self.assertTrue(pls["connected"])
        self.assertEqual([p["id"] for p in pls["playlists"]], ["plA", "plB"])
        self.assertEqual(pls["playlists"][0]["name"], "Big List")

    def test_callback_with_error_shows_message(self):
        status = None
        try:
            self.raw("/callback?error=access_denied&error_description=User+denied")
        except urllib.error.HTTPError as e:
            status, body = e.code, e.read().decode()
        self.assertEqual(status, 400)
        self.assertIn("failed", body)

    def test_link_compare_flow(self):
        # authorize first
        _, res = self.post("/api/spotify/auth/start")
        state = urllib.parse.parse_qs(urllib.parse.urlparse(res["authorize_url"]).query)["state"][0]
        self.raw("/callback?code=abc&state=" + urllib.parse.quote(state))

        # add a link: plA (3 spotify tracks) against Genre / Big List (4 traktor tracks:
        # Alpha, Beta, Gamma (Ext Remix), Delta)
        status, res = self.post("/api/links", {"link": {
            "name": "List",
            "spotify": {"id": "https://open.spotify.com/playlist/plA?si=x", "name": "Big List"},
            "traktor": "Genre / Big List",
        }})
        self.assertEqual(status, 200, res)
        link = res["overview"]["links"][0]
        self.assertEqual(link["name"], "List")
        self.assertEqual(link["total"], 3)
        self.assertEqual(link["matched"], 2)     # Alpha + Beta
        self.assertEqual(link["missing"], 1)     # Lost Track
        self.assertEqual(link["extra_count"], 2) # Gamma + Delta are unmatched by the fake spotify tracks
        self.assertEqual(link["missing_rows"][0]["spotify"]["title"], "Lost Track")
        self.assertEqual(link["spotify"]["id"], "plA")
        self.assertTrue(link["traktor"]["exists"])
        self.assertEqual(link["spotify"]["error"], "")

        # the link is persisted to config.json
        with open(self.cfg_path, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["playlists"][0]["spotify"]["id"], "plA")
        self.assertEqual(saved["playlists"][0]["traktor"], "Genre / Big List")

        # re-linking the same playlist replaces the link instead of duplicating
        status, res = self.post("/api/links", {"link": {
            "name": "Big List 2", "spotify": {"id": "plA"}, "traktor": "Genre / Tiny"}})
        self.assertEqual(len(res["overview"]["links"]), 1)
        link = res["overview"]["links"][0]
        self.assertEqual(link["name"], "Big List 2")
        self.assertEqual(link["traktor"]["playlist"], "Genre / Tiny")
        # Tiny only has Crab Rave: nothing matches
        self.assertEqual(link["matched"], 0)
        self.assertEqual(link["missing"], 3)

        # delete
        status, res = self.post("/api/links/delete", {"key": "plA"})
        self.assertEqual(res["overview"]["links"], [])

    def test_compare_without_connection_still_returns_error_info(self):
        with open(self.cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["playlists"] = [{"name": "X", "spotify": {"id": "plA"}, "traktor": "Genre / Big List"}]
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        status, res = self.post("/api/config", cfg)   # reloads config
        self.assertEqual(status, 200)
        status, ov = self.get("/api/overview")
        link = ov["links"][0]
        self.assertEqual(link["total"], 0)
        self.assertTrue(link["spotify"]["error"])  # not connected message
        self.assertEqual(link["name"], "X")

    def test_refresh_spotify_endpoint(self):
        _, res = self.post("/api/spotify/auth/start")
        state = urllib.parse.parse_qs(urllib.parse.urlparse(res["authorize_url"]).query)["state"][0]
        self.raw("/callback?code=abc&state=" + urllib.parse.quote(state))
        status, r = self.post("/api/spotify/refresh", {"id": "plA"})
        self.assertEqual(status, 200, r)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["total"], 4)
        self.assertEqual(r["tracks"], 3)

    def test_spotify_playlist_endpoint(self):
        _, res = self.post("/api/spotify/auth/start")
        state = urllib.parse.parse_qs(urllib.parse.urlparse(res["authorize_url"]).query)["state"][0]
        self.raw("/callback?code=abc&state=" + urllib.parse.quote(state))
        status, r = self.get("/api/spotify/playlist?id=https%3A%2F%2Fopen.spotify.com%2Fplaylist%2FplA")
        self.assertTrue(r["ok"])
        self.assertEqual(r["name"], "Big List")
        self.assertEqual(len(r["tracks"]), 3)
        self.assertEqual(r["tracks"][0]["title"], "Alpha")
        # unknown playlist -> ok False with an error message
        status, r = self.get("/api/spotify/playlist?id=nope")
        self.assertFalse(r["ok"])
        self.assertIn("404", r["error"])

    def test_not_connected_playlists_endpoint(self):
        status, r = self.get("/api/spotify/playlists")
        self.assertEqual(status, 200)
        self.assertFalse(r["connected"])
        self.assertTrue(r["error"])

    # -- helpers for the newer features ---------------------------------------
    def _authorize(self):
        _, res = self.post("/api/spotify/auth/start")
        state = urllib.parse.parse_qs(urllib.parse.urlparse(res["authorize_url"]).query)["state"][0]
        self.raw("/callback?code=abc&state=" + urllib.parse.quote(state))

    def _link(self, name="List", spotify_id="plA", traktor="Genre / Big List"):
        _, res = self.post("/api/links", {"link": {
            "name": name, "spotify": {"id": spotify_id, "name": name},
            "traktor": traktor}})
        return res

    # -- ignore missing Spotify tracks ------------------------------------------
    def test_ignore_missing(self):
        self._authorize()
        res = self._link(name="One")
        link = res["overview"]["links"][0]
        self.assertEqual(link["missing"], 1)                  # "Lost Track" (sp3)
        self.assertEqual(link["ignored_missing_count"], 0)
        self.assertEqual(link["coverage"], 66.7)              # 2 of 3
        status, res = self.post("/api/extras/ignore_missing", {
            "playlist_id": "plA", "spotify_id": "sp3", "ignore": True})
        self.assertEqual(status, 200)
        link = res["overview"]["links"][0]
        self.assertEqual(link["missing"], 0)
        self.assertEqual(link["ignored_missing_count"], 1)
        self.assertEqual(link["ignored_missing"], ["sp3"])
        self.assertEqual(link["ignored_missing_rows"][0]["spotify"]["title"], "Lost Track")
        self.assertEqual(link["missing_rows"], [])
        # ignored tracks don't hurt coverage: 2 matched of 2 considered
        self.assertEqual(link["considered"], 2)
        self.assertEqual(link["coverage"], 100.0)
        # un-ignore
        _, res = self.post("/api/extras/ignore_missing", {
            "playlist_id": "plA", "spotify_id": "sp3", "ignore": False})
        link = res["overview"]["links"][0]
        self.assertEqual(link["missing"], 1)
        self.assertEqual(link["ignored_missing_count"], 0)
        self.assertEqual(link["coverage"], 66.7)

    def test_ignore_missing_requires_fields_and_known_link(self):
        self._authorize()
        self._link(name="One")
        status, _ = self.post("/api/extras/ignore_missing", {"playlist_id": "plA"})
        self.assertEqual(status, 400)
        status, _ = self.post("/api/extras/ignore_missing", {
            "playlist_id": "nope", "spotify_id": "sp3", "ignore": True})
        self.assertEqual(status, 404)

    def test_ignored_missing_survives_relink(self):
        self._authorize()
        self._link(name="One")
        self.post("/api/extras/ignore_missing", {"playlist_id": "plA", "spotify_id": "sp3", "ignore": True})
        res = self._link(name="Renamed")
        link = res["overview"]["links"][0]
        self.assertEqual(link["ignored_missing_count"], 1)

    def test_folder_endpoints_removed(self):
        status, _ = self.post("/api/folders", {"folders": ["X"]})
        self.assertEqual(status, 404)
        status, _ = self.post("/api/folders/rename", {"old": "X", "new": "Y"})
        self.assertEqual(status, 404)

    # -- Spotify folders endpoint (backed by local desktop storage) ---------------
    def test_spotify_folders_endpoint(self):
        status, r = self.get("/api/spotify/folders")
        self.assertEqual(status, 200)
        # the test machine may or may not have a Spotify desktop cache; the
        # response shape must always be the same
        self.assertIn("ok", r)
        self.assertIn("tree", r)
        self.assertIn("pinned", r)
        self.assertIsInstance(r["tree"], list)

    # -- own order + sort persistence -------------------------------------------
    def test_own_order(self):
        self._authorize()
        self._link(name="A", spotify_id="plA")
        self._link(name="B", spotify_id="plB")
        # default own order follows config order
        _, ov = self.get("/api/overview")
        self.assertEqual([l["name"] for l in ov["links"]], ["A", "B"])
        # reorder: B first
        _, res = self.post("/api/order", {"order": ["plB", "plA"]})
        self.assertEqual([l["name"] for l in res["overview"]["links"]], ["B", "A"])
        self.assertEqual(res["overview"]["order"], ["plB", "plA"])
        # persisted in config.json
        with open(self.cfg_path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["order"], ["plB", "plA"])
        # overview still returns them in the saved order
        _, ov = self.get("/api/overview")
        self.assertEqual([l["name"] for l in ov["links"]], ["B", "A"])

    def test_sort_persisted(self):
        status, r = self.post("/api/sort", {"key": "coverage", "dir": "asc"})
        self.assertTrue(r["ok"])
        _, ov = self.get("/api/overview")
        self.assertEqual(ov["sort"], {"key": "coverage", "dir": "asc"})
        # invalid dir falls back to desc
        self.post("/api/sort", {"key": "name", "dir": "weird"})
        _, ov = self.get("/api/overview")
        self.assertEqual(ov["sort"], {"key": "name", "dir": "desc"})

    # -- extras: ignore / merge ---------------------------------------------------
    def test_ignore_extra(self):
        self._authorize()
        res = self._link(name="One")
        link = res["overview"]["links"][0]
        self.assertEqual(link["extra_count"], 2)
        extra_key = link["extra_rows"][0]["key"]
        _, res = self.post("/api/extras/ignore", {"playlist_id": "plA", "traktor_key": extra_key, "ignore": True})
        link = res["overview"]["links"][0]
        self.assertEqual(link["extra_count"], 1)
        self.assertEqual(link["ignored_count"], 1)
        self.assertEqual(link["ignored_rows"][0]["key"], extra_key)
        self.assertNotIn(extra_key, [e["key"] for e in link["extra_rows"]])
        self.assertIn(extra_key, link["ignored_extras"])
        # un-ignore
        _, res = self.post("/api/extras/ignore", {"playlist_id": "plA", "traktor_key": extra_key, "ignore": False})
        link = res["overview"]["links"][0]
        self.assertEqual(link["extra_count"], 2)
        self.assertEqual(link["ignored_count"], 0)
        # unknown link -> 404
        status, _ = self.post("/api/extras/ignore", {"playlist_id": "nope", "traktor_key": extra_key, "ignore": True})
        self.assertEqual(status, 404)

    def test_merge_extra(self):
        self._authorize()
        res = self._link(name="One")
        link = res["overview"]["links"][0]
        # "Lost Track" (sp3) is missing; Gamma/Delta are extras
        self.assertEqual(link["missing"], 1)
        self.assertEqual(link["extra_count"], 2)
        missing_sp = link["missing_rows"][0]["spotify"]
        self.assertEqual(missing_sp["spotify_id"], "sp3")
        gamma_key = next(e["key"] for e in link["extra_rows"] if e["title"] == "Gamma (Ext Remix)")
        _, res = self.post("/api/extras/merge", {
            "playlist_id": "plA", "traktor_key": gamma_key, "spotify_id": "sp3"})
        link = res["overview"]["links"][0]
        self.assertEqual(link["missing"], 0)
        self.assertEqual(link["matched"], 3)
        self.assertEqual(link["extra_count"], 1)
        # the merged pair shows up as manual in the matched rows
        manual = [m for m in link["matched_rows"] if m.get("manual")]
        self.assertEqual(len(manual), 1)
        self.assertEqual(manual[0]["spotify"]["spotify_id"], "sp3")
        self.assertEqual(manual[0]["traktor"]["key"], gamma_key)
        self.assertEqual(link["merges"], {gamma_key: "sp3"})
        # merging also removes the extra from the ignored list
        # unmerge -> back to missing + extra
        _, res = self.post("/api/extras/merge", {
            "playlist_id": "plA", "traktor_key": gamma_key, "spotify_id": None})
        link = res["overview"]["links"][0]
        self.assertEqual(link["missing"], 1)
        self.assertEqual(link["extra_count"], 2)
        self.assertEqual(link["merges"], {})

    def test_auto_merge_by_title_and_duration(self):
        # Traktor extras whose artist metadata is wrong (a label name, an old
        # tag) but whose title and duration match a missing Spotify track are
        # merged automatically.  A different duration is NOT merged.
        from parse import SpotifyTrack, TraktorTrack
        from app import App
        cands = [
            TraktorTrack("k1", "Bristol Style", "Born On Road", "p1", playtime=161.0),
            TraktorTrack("k2", "TEST ME", "Chanmina", "p2", playtime=172.0),
            TraktorTrack("k3", "Other", "X", "p3", playtime=200.0),
        ]
        sp = [
            SpotifyTrack("Bristol Style", "Kelvin 373, Aries", duration_ms=160465),
            SpotifyTrack("Test Me", "Gouki", duration_ms=223448),      # 51s off
            SpotifyTrack("Other", "X", duration_ms=200000),
        ]
        pairs = App._auto_merge_pairs(sp, cands, [0, 1], [0, 1, 2])
        self.assertEqual(pairs, {0: 0})       # only Bristol Style (161 vs 160s)
        # near-equal durations of different songs by the same title also merge
        pairs = App._auto_merge_pairs(
            [SpotifyTrack("Bristol Style", "Someone", duration_ms=160465)],
            [TraktorTrack("k1", "Bristol Style", "Born On Road", "p1", playtime=164.5)],
            [0], [0])
        self.assertEqual(pairs, {0: 0})

    def test_merge_extra_newest_merge_wins_for_the_same_spotify_track(self):
        # two Traktor entries merged to the same Spotify track: the newest
        # merge is the one that counts (the other stays an extra)
        self._authorize()
        res = self._link(name="One")
        link = res["overview"]["links"][0]
        gamma_key = next(e["key"] for e in link["extra_rows"] if e["title"] == "Gamma (Ext Remix)")
        delta_key = next(e["key"] for e in link["extra_rows"] if e["title"] == "Delta")
        self.post("/api/extras/merge", {"playlist_id": "plA", "traktor_key": gamma_key, "spotify_id": "sp3"})
        _, res = self.post("/api/extras/merge", {"playlist_id": "plA", "traktor_key": delta_key, "spotify_id": "sp3"})
        link = res["overview"]["links"][0]
        manual = [m for m in link["matched_rows"] if m.get("manual")]
        self.assertEqual(len(manual), 1)
        self.assertEqual(manual[0]["traktor"]["key"], delta_key)   # the newest merge
        self.assertEqual(link["missing"], 0)
        self.assertEqual(link["extra_count"], 1)                    # gamma is an extra now

    def test_merge_extra_drops_ignored(self):
        self._authorize()
        res = self._link(name="One")
        link = res["overview"]["links"][0]
        gamma_key = next(e["key"] for e in link["extra_rows"] if e["title"] == "Gamma (Ext Remix)")
        self.post("/api/extras/ignore", {"playlist_id": "plA", "traktor_key": gamma_key, "ignore": True})
        _, res = self.post("/api/extras/merge", {"playlist_id": "plA", "traktor_key": gamma_key, "spotify_id": "sp3"})
        link = res["overview"]["links"][0]
        self.assertEqual(link["ignored_count"], 0)
        self.assertEqual(link["ignored_extras"], [])

    # -- search + add to Spotify ---------------------------------------------------
    def test_search_endpoint(self):
        self._authorize()
        status, r = self.post("/api/spotify/search", {"q": "Lost Track"})
        self.assertTrue(r["ok"])
        self.assertEqual([x["spotify_id"] for x in r["results"]], ["cat1", "cat2"])
        self.assertEqual(r["results"][0]["title"], "Lost Track")
        # empty query -> no results, still ok
        status, r = self.post("/api/spotify/search", {"q": "  "})
        self.assertTrue(r["ok"])
        self.assertEqual(r["results"], [])

    def test_search_without_connection(self):
        status, r = self.post("/api/spotify/search", {"q": "Lost Track"})
        self.assertFalse(r["ok"])
        self.assertTrue(r["error"])

    def test_add_track_to_spotify(self):
        self._authorize()
        self._link(name="One")
        status, r = self.post("/api/spotify/add", {"playlist_id": "plA", "spotify_id": "cat1"})
        self.assertEqual(status, 200)
        self.assertTrue(r["ok"], r)
        # the playlist snapshot was refreshed: now 4 spotify tracks, and the new
        # track appears in the overview (and its image is exposed for thumbnails)
        link = r["overview"]["links"][0]
        self.assertEqual(link["total"], 4)
        titles = [m["spotify"]["title"] for m in link["matched_rows"] + link["missing_rows"]]
        self.assertIn("Lost Track", titles)
        # cat1 is the same title/artist as sp3 -> should auto-match the Traktor
        # track of the same name? It's an extra, so it stays in missing/extra
        allsp = link["matched_rows"] + link["missing_rows"]
        added = next(m["spotify"] for m in allsp if m["spotify"]["spotify_id"] == "cat1")
        self.assertEqual(added["image"], "https://img/cat1.jpg")
        # the write went through the API as POST /playlists/plA/items
        self.assertEqual(self.fake.writes[-1][0], "POST")
        self.assertEqual(self.fake.writes[-1][2]["uris"], ["spotify:track:cat1"])

    def test_add_track_requires_fields(self):
        status, r = self.post("/api/spotify/add", {"playlist_id": "plA"})
        self.assertEqual(status, 400)

    # -- missing list height (shared, configurable) --------------------------------
    def test_missing_height_default_and_update(self):
        status, st = self.get("/api/state")
        self.assertEqual(st["missing_height"], 374)      # default
        status, r = self.post("/api/missing_height", {"height": 520})
        self.assertEqual(status, 200)
        self.assertEqual(r["missing_height"], 520)
        _, ov = self.get("/api/overview")
        self.assertEqual(ov["missing_height"], 520)
        _, st = self.get("/api/state")
        self.assertEqual(st["missing_height"], 520)
        # persisted in config.json
        with open(self.cfg_path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["missing_height"], 520)
        # clamps nonsense values
        _, r = self.post("/api/missing_height", {"height": 5})
        self.assertEqual(r["missing_height"], 60)
        _, r = self.post("/api/missing_height", {"height": 999999})
        self.assertEqual(r["missing_height"], 4000)
        _, r = self.post("/api/missing_height", {"height": "abc"})
        self.assertEqual(r["missing_height"], 374)

    def test_missing_height_via_config(self):
        status, r = self.post("/api/config", {"missing_height": 300})
        self.assertEqual(status, 200)
        self.assertEqual(r["config"]["missing_height"], 300)
        self.assertEqual(r["state"]["missing_height"], 300)

    # -- Traktor folder tree ---------------------------------------------------------
    def test_state_has_traktor_tree(self):
        status, st = self.get("/api/state")
        tree = st["traktor_tree"]
        types = [(n["type"], n.get("name")) for n in tree]
        # top-level playlist entries sort by display, folder "Genre" sits between
        self.assertEqual(types, [("playlist", "Empty"), ("folder", "Genre"),
                                 ("playlist", "Top rated")])
        genre = tree[1]
        self.assertEqual(genre["count"], 2)
        names = [c.get("name") for c in genre["children"]]
        self.assertEqual(names, ["Big List", "Tiny"])
        big = genre["children"][0]
        self.assertEqual(big["type"], "playlist")
        self.assertEqual(big["display"], "Genre / Big List")
        self.assertEqual(big["tracks"], 4)

    # -- run command -------------------------------------------------------------------
    def test_run_without_command_configured(self):
        self._authorize()
        self._link(name="One")
        status, r = self.post("/api/run", {"playlist_id": "plA", "spotify_id": "sp3"})
        self.assertEqual(status, 200)
        self.assertFalse(r["ok"])
        self.assertIn("No command configured", r["error"])

    def test_run_requires_fields(self):
        status, _ = self.post("/api/run", {"playlist_id": "plA"})
        self.assertEqual(status, 400)
        status, _ = self.post("/api/run", {"spotify_id": "sp3"})
        self.assertEqual(status, 400)

    def test_run_unknown_link_404(self):
        self.post("/api/config", {"command": "something.exe {link}"})
        status, _ = self.post("/api/run", {"playlist_id": "nope", "spotify_id": "sp3"})
        self.assertEqual(status, 404)

    def test_command_in_config(self):
        status, r = self.post("/api/config", {"command": "  something.exe {link}  "})
        self.assertEqual(r["config"]["command"], "something.exe {link}")
        _, st = self.get("/api/state")
        self.assertEqual(st["command"], "something.exe {link}")


def _nml_for_dir(lib_dir: str, files: list[str], playlists: dict[str, list[str]],
                 titles: list[str] | None = None) -> str:
    """Build a small Traktor NML for real files in ``lib_dir``.

    ``playlists`` maps playlist name -> file names from ``files``.
    """
    drive, rest = os.path.splitdrive(os.path.abspath(lib_dir))
    vol = drive or ""                     # e.g. "C:" on Windows, "" on POSIX
    parts = [p for p in rest.replace("\\", "/").split("/") if p]
    dir_raw = "/:" + "/:".join(parts) + "/:" if parts else "/:"
    entries = []
    for i, name in enumerate(files):
        title = (titles[i] if titles and i < len(titles) else None) or f"Track {i + 1}"
        entries.append(
            f'<ENTRY TITLE="{title}" ARTIST="Artist {i + 1}">'
            f'<LOCATION DIR="{dir_raw}" FILE="{name}" VOLUME="{vol}" VOLUMEID="x"></LOCATION>'
            f'<INFO PLAYTIME="200"></INFO></ENTRY>')
    nodes = []
    for pname, pfiles in playlists.items():
        rows = "".join(
            f'<ENTRY><PRIMARYKEY TYPE="TRACK" KEY="{vol}{dir_raw}{f}"></PRIMARYKEY></ENTRY>'
            for f in pfiles)
        nodes.append(
            f'<NODE TYPE="FOLDER" NAME="{pname}"><SUBNODES COUNT="1">'
            f'<NODE TYPE="PLAYLIST" NAME="List"><PLAYLIST ENTRIES="{len(pfiles)}" TYPE="LIST" UUID="u-{pname}">'
            f'{rows}</PLAYLIST></NODE></SUBNODES></NODE>')
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="no" ?>'
        '<NML VERSION="20"><HEAD PROGRAM="Traktor Pro 4"></HEAD>'
        f'<COLLECTION ENTRIES="{len(files)}">{"".join(entries)}</COLLECTION>'
        '<PLAYLISTS><NODE TYPE="FOLDER" NAME="$ROOT"><SUBNODES COUNT="' + str(len(nodes)) + '">'
        + "".join(nodes) +
        '</SUBNODES></NODE></PLAYLISTS></NML>')


class RunCommandTests(unittest.TestCase):
    """The ▶ Run feature: command template, placeholders and working directory."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="po-run-")
        self.lib = os.path.join(self.tmp, "lib")
        os.makedirs(self.lib)
        self.files = ["01. Alpha.aiff", "02. Beta.mp3", "03. Gamma.mp3", "04. Delta.aiff",
                      "05. Epsilon.mp3"]
        for f in self.files:
            with open(os.path.join(self.lib, f), "wb") as fh:
                fh.write(b"x")
        self.nml = os.path.join(self.tmp, "collection.nml")
        with open(self.nml, "w", encoding="utf-8") as fh:
            fh.write(_nml_for_dir(self.lib, self.files, {
                "Big List": self.files[:4],
                "Tiny": self.files[4:],
            }))
        self.cfg_path = os.path.join(self.tmp, "config.json")
        self._orig_token = app_mod.TOKEN_PATH
        self._orig_cache = app_mod.CACHE_DIR
        app_mod.TOKEN_PATH = os.path.join(self.tmp, "token.json")
        app_mod.CACHE_DIR = os.path.join(self.tmp, "cache")
        self.app = app_mod.App(self.cfg_path)
        self.app.cfg["traktor_nml"] = self.nml.replace("\\", "/")
        self.app.cfg["playlists"] = [{
            "name": "One", "spotify": {"id": "plA", "name": "One"},
            "traktor": "Big List / List"}]
        # write a playlist snapshot for plA into the app's cache dir
        cache_file = os.path.join(app_mod.CACHE_DIR, "plA.json")
        os.makedirs(app_mod.CACHE_DIR, exist_ok=True)
        with open(cache_file, "w", encoding="utf-8") as fh:
            json.dump({
                "id": "plA", "name": "One", "owner": "Owner", "total": 3,
                "tracks": [
                    {"title": "Alpha", "artist": "Artist 1", "album": "A", "isrc": "",
                     "spotify_id": "sp1", "duration_ms": 1000, "image": ""},
                    {"title": "Some Missing Song", "artist": "Artist X", "album": "B",
                     "isrc": "", "spotify_id": "spMissing", "duration_ms": 1000, "image": ""},
                    # several artists: the raw list (as the API stores it) + joined string
                    {"title": "Collab", "artist": "First Artist, Second Artist, Third",
                     "artists": ["First Artist", "Second Artist", "Third"], "album": "C",
                     "isrc": "", "spotify_id": "spMulti", "duration_ms": 1000, "image": ""},
                    # older snapshot without the artists list: split on ", "
                    {"title": "Old Collab", "artist": "Solo, Guest", "album": "D",
                     "isrc": "", "spotify_id": "spOld", "duration_ms": 1000, "image": ""},
                ],
            }, fh)

    def tearDown(self):
        app_mod.TOKEN_PATH = self._orig_token
        app_mod.CACHE_DIR = self._orig_cache

    def _command(self, body: str) -> str:
        """A python one-liner that writes its argv + cwd to marker.json."""
        code = ("import sys,os,json;open('marker.json','w').write("
                "json.dumps({'argv':sys.argv[1:],'cwd':os.getcwd()}))")
        return f'"{sys.executable}" -c "{code}" {body}'

    def _run(self, template: str, spotify_id: str = "spMissing"):
        self.app.cfg["command"] = template
        res = self.app.run_command("plA", spotify_id)
        marker = os.path.join(self.lib, "marker.json")
        for _ in range(100):
            if os.path.exists(marker):
                break
            time.sleep(0.05)
        time.sleep(0.15)  # let the writer finish
        with open(marker, encoding="utf-8") as fh:
            return res, json.load(fh)

    def test_placeholder_link_and_cwd(self):
        res, marker = self._run(self._command("{link}"))
        self.assertTrue(res["ok"])
        self.assertEqual(res["link"], "https://open.spotify.com/track/spMissing")
        self.assertEqual(marker["argv"], ["https://open.spotify.com/track/spMissing"])
        # started in the folder where the playlist's files live
        self.assertEqual(os.path.normcase(marker["cwd"]), os.path.normcase(self.lib))
        self.assertEqual(os.path.normcase(res["cwd"]), os.path.normcase(self.lib))

    def test_placeholders_title_artist_id(self):
        res, marker = self._run(self._command("{spotify_id}|{title}|{artist}|{link}"))
        self.assertTrue(res["ok"])
        self.assertEqual(marker["argv"], [
            "spMissing|Some Missing Song|Artist X|https://open.spotify.com/track/spMissing"])

    def test_artist_placeholder_is_first_artist_only(self):
        res, marker = self._run(self._command("{artist}"), spotify_id="spMulti")
        self.assertEqual(marker["argv"], ["First Artist"])
        # {artists} keeps all of them
        res, marker = self._run(self._command("{artists}"), spotify_id="spMulti")
        self.assertEqual(marker["argv"], ["First Artist, Second Artist, Third"])

    def test_artist_placeholder_falls_back_to_string_split(self):
        # old snapshot without an "artists" list: split the joined string
        res, marker = self._run(self._command("{artist}"), spotify_id="spOld")
        self.assertEqual(marker["argv"], ["Solo"])

    # -- command templates ----------------------------------------------------
    def test_template_save_activate_rename_delete(self):
        r = self.app.save_command_template("Download", "dl.exe {link}")
        self.assertEqual(r["commands"], [{"name": "Download", "command": "dl.exe {link}"}])
        self.assertEqual(r["command"], "dl.exe {link}")
        self.assertEqual(r["active"], "Download")
        self.assertEqual(self.app.active_command_name(), "Download")
        # a second template
        r = self.app.save_command_template("Play", "ffplay {link}")
        self.assertEqual([t["name"] for t in r["commands"]], ["Download", "Play"])
        self.assertEqual(r["command"], "ffplay {link}")
        self.assertEqual(self.app.active_command_name(), "Play")
        # activate the first again
        r = self.app.activate_command_template("Download")
        self.assertEqual(r["command"], "dl.exe {link}")
        self.assertEqual(r["active"], "Download")
        # update/rename the active template
        r = self.app.save_command_template("Fetch", "dl.exe --new {link}", old_name="Download")
        self.assertEqual([t["name"] for t in r["commands"]], ["Fetch", "Play"])
        self.assertEqual(r["command"], "dl.exe --new {link}")
        self.assertEqual(r["active"], "Fetch")
        # delete the active template -> falls back to the first remaining
        r = self.app.delete_command_template("Fetch")
        self.assertEqual(r["commands"], [{"name": "Play", "command": "ffplay {link}"}])
        self.assertEqual(r["command"], "ffplay {link}")
        self.assertEqual(r["active"], "Play")
        # delete the last one -> no active command
        r = self.app.delete_command_template("Play")
        self.assertEqual(r["commands"], [])
        self.assertEqual(r["command"], "")
        self.assertEqual(r["active"], "")
        with self.assertRaises(KeyError):
            self.app.delete_command_template("nope")
        with self.assertRaises(KeyError):
            self.app.activate_command_template("nope")

    def test_template_validation(self):
        with self.assertRaises(ValueError):
            self.app.save_command_template("", "x.exe {link}")
        with self.assertRaises(ValueError):
            self.app.save_command_template("Name", "  ")

    def test_persisted_templates_survive_reload(self):
        self.app.save_command_template("A", "a.exe {link}")
        self.app.save_command_template("B", "b.exe {link}")
        again = app_mod.App(self.cfg_path)
        self.assertEqual([t["name"] for t in again.command_templates()], ["A", "B"])
        self.assertEqual(again.cfg["command"], "b.exe {link}")
        self.assertEqual(again.active_command_name(), "B")

    def test_http_template_endpoints(self):
        httpd = server_mod.make_server(0, self.cfg_path)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"

        def post(path, body):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            try:
                with _local_open(req) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))
        try:
            st, r = post("/api/commands/save", {"name": "T1", "command": "one.exe {link}"})
            self.assertEqual(st, 200)
            self.assertEqual(r["commands"], [{"name": "T1", "command": "one.exe {link}"}])
            self.assertEqual(r["state"]["command"], "one.exe {link}")
            self.assertEqual(r["state"]["commands"], [{"name": "T1", "command": "one.exe {link}"}])
            self.assertEqual(r["state"]["active_command"], "T1")
            st, r = post("/api/commands/save", {"name": "T2", "command": "two.exe {link}"})
            st, r = post("/api/commands/activate", {"name": "T1"})
            self.assertEqual(r["command"], "one.exe {link}")
            self.assertEqual(r["state"]["active_command"], "T1")
            st, r = post("/api/commands/delete", {"name": "T1"})
            self.assertEqual(r["state"]["active_command"], "T2")
            self.assertEqual(r["state"]["command"], "two.exe {link}")
            st, r = post("/api/commands/delete", {"name": "nope"})
            self.assertEqual(st, 404)
            st, r = post("/api/commands/save", {"name": "", "command": "x"})
            self.assertEqual(st, 400)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_quoted_command_path_with_spaces(self):
        # a path with spaces (the python exe path may contain spaces) stays one arg
        res, marker = self._run(self._command("x"))
        self.assertTrue(res["ok"])
        self.assertEqual(marker["argv"], ["x"])

    def test_missing_exe_reports_error(self):
        # the job is created (and queued then started); the command runs into
        # "not found" inside the job — it never raises
        self.app.cfg["command"] = "definitely-not-a-real-exe-xyz.exe {link}"
        res = self.app.run_command("plA", "spMissing")
        self.assertTrue(res["ok"])
        job = self.app.get_job(res["job_id"])
        for _ in range(100):
            if job["status"] in ("done", "failed"):
                break
            time.sleep(0.05)
        self.assertEqual(job["status"], "failed")
        self.assertIn("not found", job["error"].lower())

    # -- one command at a time (queue) ----------------------------------------
    def test_commands_do_not_run_at_the_same_time(self):
        # two long-ish commands: the second waits until the first has finished
        code = ("import time;print('start');time.sleep(0.5);print('end')")
        self.app.cfg["command"] = self._print_command(code)
        r1 = self.app.run_command("plA", "spMissing")
        r2 = self.app.run_command("plA", "spMulti")
        self.assertEqual(r1["status"], "running")
        self.assertEqual(r2["status"], "queued")
        # only one process is running at any time
        end = time.time() + 10
        while time.time() < end:
            jobs = {j["id"]: j for j in self.app.list_jobs()}
            running = [j for j in jobs.values() if j["status"] == "running"]
            self.assertLessEqual(len(running), 1)
            if all(jobs[jid]["status"] in ("done", "failed") for jid in (r1["job_id"], r2["job_id"])):
                break
            time.sleep(0.03)
        j1 = self.app.get_job(r1["job_id"])
        j2 = self.app.get_job(r2["job_id"])
        self.assertEqual(j1["status"], "done")
        self.assertEqual(j2["status"], "done")
        self.assertEqual(j1["output"], ["start", "end"])
        self.assertEqual(j2["output"], ["start", "end"])
        # the second only started after the first was done
        self.assertGreaterEqual(j2["started_at"], j1["ended_at"])
        self.assertGreater(j1["ended_at"], j1["started_at"])

    def test_queue_runs_jobs_in_order(self):
        self.app.cfg["command"] = self._print_command("import time;time.sleep(0.05);print('ok')")
        results = [self.app.run_command("plA", "spMissing") for _ in range(4)]
        self.assertEqual(results[0]["status"], "running")
        self.assertEqual([r["status"] for r in results[1:]], ["queued"] * 3)
        for r in results:
            self._wait_job(r["job_id"])
        starts = [self.app.get_job(r["job_id"])["started_at"] for r in results]
        self.assertEqual(starts, sorted(starts))     # FIFO
        ends = [self.app.get_job(r["job_id"])["ended_at"] for r in results]
        self.assertEqual(ends, sorted(ends))

    def test_queue_continues_after_a_failed_command(self):
        code = "import sys;print('bad');sys.exit(2)"
        self.app.cfg["command"] = self._print_command(code)
        r1 = self.app.run_command("plA", "spMissing")
        self.app.cfg["command"] = self._print_command("import time;print('second')")
        r2 = self.app.run_command("plA", "spMulti")
        self.assertEqual(r2["status"], "queued")
        self._wait_job(r1["job_id"])
        j2 = self._wait_job(r2["job_id"])
        self.assertEqual(j2["status"], "done")
        self.assertEqual(j2["output"], ["second"])

    def test_queue_http_status(self):
        code = "import time;time.sleep(0.4);print('ok')"
        httpd = server_mod.make_server(0, self.cfg_path)
        httpd.app.cfg["traktor_nml"] = self.nml.replace("\\", "/")
        httpd.app.cfg["playlists"] = self.app.cfg["playlists"]
        httpd.app.cfg["command"] = self._print_command(code)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            def post(spotify_id):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/run",
                    data=json.dumps({"playlist_id": "plA", "spotify_id": spotify_id}).encode(),
                    headers={"Content-Type": "application/json"}, method="POST")
                with _local_open(req) as r:
                    return json.loads(r.read().decode("utf-8"))

            a = post("spMissing")
            b = post("spMulti")
            self.assertEqual(a["status"], "running")
            self.assertEqual(b["status"], "queued")
            self.assertIsNone(b["pid"])
            with _local_open(f"http://127.0.0.1:{port}/api/queue") as r:
                queue = json.loads(r.read().decode("utf-8"))
            statuses = {j["id"]: j["status"] for j in queue["jobs"]}
            self.assertEqual(statuses[a["job_id"]], "running")
            self.assertEqual(statuses[b["job_id"]], "queued")
            for jid in (a["job_id"], b["job_id"]):
                for _ in range(100):
                    with _local_open(f"http://127.0.0.1:{port}/api/job?id={jid}") as r:
                        job = json.loads(r.read().decode("utf-8"))["job"]
                    if job["status"] in ("done", "failed"):
                        break
                    time.sleep(0.05)
                self.assertEqual(job["status"], "done")
                self.assertEqual(job["output"], ["ok"])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_no_command_raises(self):
        self.app.cfg["command"] = ""
        with self.assertRaises(ValueError):
            self.app.run_command("plA", "spMissing")

    def test_playlist_file_dir(self):
        link = self.app.cfg["playlists"][0]
        self.assertEqual(os.path.normcase(self.app.playlist_file_dir(link)),
                         os.path.normcase(self.lib))

    def test_matched_files_dir_wins_over_extras(self):
        # the playlist's own (matched) files live in lib; its extras in "other"
        other = os.path.join(self.tmp, "other")
        os.makedirs(other, exist_ok=True)
        self.app.compare_link = lambda link: {
            "matched_rows": [{"traktor": {"path": os.path.join(self.lib, "01. Alpha.aiff"),
                                          "exists": True}}],
            "extra_rows": [{"path": os.path.join(other, f"x{i}.mp3"), "exists": True}
                           for i in range(5)],
        }
        link = {"spotify": {"id": "plA"}}
        self.assertEqual(os.path.normcase(self.app.playlist_file_dir(link)),
                         os.path.normcase(self.lib))

    def test_playlist_file_dir_falls_back_to_extras(self):
        other = os.path.join(self.tmp, "other2")
        os.makedirs(other, exist_ok=True)
        self.app.compare_link = lambda link: {
            "matched_rows": [],
            "extra_rows": [{"path": os.path.join(other, "y.mp3"), "exists": True}],
        }
        link = {"spotify": {"id": "plA"}}
        self.assertEqual(os.path.normcase(self.app.playlist_file_dir(link)),
                         os.path.normcase(other))

    def test_most_common_dir(self):
        from app import App
        self.assertEqual(App._most_common_dir([]), "")
        a = os.path.join(self.tmp, "a")
        b = os.path.join(self.tmp, "b")
        paths = [os.path.join(a, "1.mp3"), os.path.join(a, "2.mp3"), os.path.join(b, "3.mp3")]
        self.assertEqual(os.path.normcase(App._most_common_dir(paths)), os.path.normcase(a))
        # a tie picks deterministically (the lexicographically greater path)
        self.assertEqual(os.path.normcase(App._most_common_dir([os.path.join(b, "1.mp3"), os.path.join(a, "2.mp3")])),
                         os.path.normcase(b))

    def test_http_run_endpoint(self):
        httpd = server_mod.make_server(0, self.cfg_path)
        # use the same App state (config + cache dirs are module-level paths)
        httpd.app.cfg["traktor_nml"] = self.nml.replace("\\", "/")
        httpd.app.cfg["playlists"] = self.app.cfg["playlists"]
        httpd.app.cfg["command"] = self._command("{link}")
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/run",
                data=json.dumps({"playlist_id": "plA", "spotify_id": "spMissing"}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with _local_open(req) as r:
                res = json.loads(r.read().decode("utf-8"))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["link"], "https://open.spotify.com/track/spMissing")
            self.assertIn("argv", res)
            self.assertTrue(res["pid"] > 0)
            self.assertTrue(res["job_id"])
        finally:
            httpd.shutdown()
            httpd.server_close()

    # -- captured command output (jobs) -------------------------------------------
    def _wait_job(self, job_id, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            job = self.app.get_job(job_id)
            if job is not None and job["status"] in ("done", "failed"):
                return job
            time.sleep(0.05)
        raise AssertionError("job did not finish")

    def _print_command(self, code: str) -> str:
        return f'"{sys.executable}" -c "{code}" {{link}}'

    def test_command_output_captured(self):
        code = "import sys;print('hello');print('line two');print('err line', file=sys.stderr);print(sys.argv[1])"
        self.app.cfg["command"] = self._print_command(code)
        res = self.app.run_command("plA", "spMissing")
        self.assertTrue(res["ok"])
        self.assertIn("job_id", res)
        job = self._wait_job(res["job_id"])
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["returncode"], 0)
        # stdout and stderr are merged; the interleaving order is not guaranteed
        self.assertEqual(sorted(job["output"]), sorted([
            "hello", "line two", "err line", "https://open.spotify.com/track/spMissing"]))
        self.assertEqual(job["output"][-1], "https://open.spotify.com/track/spMissing")
        self.assertEqual(job["title"], "Some Missing Song")
        self.assertEqual(job["artist"], "Artist X")
        self.assertEqual(os.path.normcase(job["cwd"]), os.path.normcase(self.lib))
        self.assertGreater(job["ended_at"], job["started_at"])

    def test_command_failure_exit_code(self):
        self.app.cfg["command"] = self._print_command("import sys;print('boom');sys.exit(3)")
        res = self.app.run_command("plA", "spMissing")
        job = self._wait_job(res["job_id"])
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["returncode"], 3)
        self.assertEqual(job["output"], ["boom"])

    def test_jobs_list_newest_first(self):
        self.app.cfg["command"] = self._print_command("print('one')")
        r1 = self.app.run_command("plA", "spMissing")
        self._wait_job(r1["job_id"])
        self.app.cfg["command"] = self._print_command("print('two')")
        r2 = self.app.run_command("plA", "spMissing")
        self._wait_job(r2["job_id"])
        jobs = self.app.list_jobs()
        self.assertEqual([j["id"] for j in jobs[:2]], [r2["job_id"], r1["job_id"]])
        self.assertEqual(jobs[0]["output"], ["two"])
        self.assertNotIn("_proc", jobs[0])
        self.assertNotIn("argv", jobs[0])

    def test_http_job_endpoints(self):
        httpd = server_mod.make_server(0, self.cfg_path)
        httpd.app.cfg["traktor_nml"] = self.nml.replace("\\", "/")
        httpd.app.cfg["playlists"] = self.app.cfg["playlists"]
        httpd.app.cfg["command"] = self._print_command("print('from http')")
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        try:
            req = urllib.request.Request(
                base + "/api/run",
                data=json.dumps({"playlist_id": "plA", "spotify_id": "spMissing"}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with _local_open(req) as r:
                run = json.loads(r.read().decode("utf-8"))
            job_id = run["job_id"]
            job = None
            for _ in range(100):
                with _local_open(base + "/api/job?id=" + job_id) as r:
                    data = json.loads(r.read().decode("utf-8"))
                job = data["job"]
                if job["status"] != "running":
                    break
                time.sleep(0.05)
            self.assertEqual(job["status"], "done")
            self.assertEqual(job["output"], ["from http"])
            with _local_open(base + "/api/jobs") as r:
                jobs = json.loads(r.read().decode("utf-8"))["jobs"]
            self.assertEqual(jobs[0]["id"], job_id)
            # unknown job -> 404
            try:
                _local_open(base + "/api/job?id=nope")
                self.fail("expected 404")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 404)
        finally:
            httpd.shutdown()
            httpd.server_close()

    # -- import the downloaded file into the Traktor playlist --------------------
    def test_import_downloaded_file_into_traktor_playlist(self):
        # the "downloader": creates a file named after the track in the cwd
        # (_print_command appends {link} as the last argument, so write the file
        # from a fixed literal name)
        fname = "Some Missing Song - Artist X.aiff"
        code = (f"import os;open({fname!r},'wb').write(b'x');print('ok')")
        self.app.cfg["command"] = self._print_command(code)
        res = self.app.run_command("plA", "spMissing")
        job = self._wait_job(res["job_id"])
        self.assertEqual(job["status"], "done")

        plan = self.app.plan_traktor_import(res["job_id"])
        self.assertEqual(plan["error"], "")
        self.assertEqual(len(plan["added"]), 1)
        self.assertTrue(plan["added"][0]["path"].lower().endswith(fname.lower()))
        self.assertEqual(plan["traktor_playlist"], "Big List / List")

        # load the collection once so the "before" comparison is real
        self.app.refresh(force=True)
        before = self.app.overview()
        link = before["links"][0]
        self.assertEqual(link["traktor"]["tracks"], 4)
        missing_before = {m["spotify"]["title"] for m in link["missing_rows"]}
        self.assertIn("Some Missing Song", missing_before)
        extra_before = link["extra_count"]

        ok = self.app.import_job_to_traktor(res["job_id"])
        self.assertEqual(ok["error"], "")
        self.assertEqual(ok["added_count"], 1)
        self.assertTrue(os.path.isfile(ok["backup"]))

        after = self.app.overview()["links"][0]
        # the new track is in the Traktor playlist: the playlist grew by one and
        # the track is no longer missing from the Spotify playlist
        self.assertEqual(after["traktor"]["tracks"], 5)
        missing_after = {m["spotify"]["title"] for m in after["missing_rows"]}
        self.assertNotIn("Some Missing Song", missing_after)
        self.assertEqual(len(missing_after), len(missing_before) - 1)
        # the new track is in the Traktor playlist: 5 tracks there now
        self.assertEqual(after["traktor"]["tracks"], 5)


    def test_mp3_does_not_count_as_existing_when_template_wants_lossless(self):
        # the "downloader" reports the track as already there (sockseek does
        # that when a file of any format is in the folder)
        tmp = tempfile.mkdtemp(prefix="po-mp3-")
        try:
            lib = os.path.join(tmp, "lib")
            os.makedirs(lib)
            mp3 = os.path.join(lib, "Some Missing Song - Artist X.mp3")
            with open(mp3, "wb") as fh:
                fh.write(b"x")
            a = app_mod.App(os.path.join(tmp, "config.json"))
            link = {"name": "One", "spotify": {"id": "plA", "name": "One"},
                    "traktor": "Big List / List"}
            a.cfg["playlists"] = [link]

            def fake_job(template):
                job = a._new_job("plA", "spMissing", "Some Missing Song", "Artist X",
                                 template, ["x"], lib, "https://open.spotify.com/track/spMissing")
                job["_track"] = {"title": "Some Missing Song", "artist": "Artist X"}
                job["_before"] = {os.path.normcase(mp3)}       # the mp3 was there before
                job["output"] = ["[002] SongJob: already exists: Artist X - Some Missing Song"]
                job["status"] = "done"
                job["started_at"] = time.time() - 5
                job["ended_at"] = time.time()
                a._jobs = [job]
                return job

            # template requires lossless (--format aiff,flac): the mp3 is NOT the
            # track "already being there" -> nothing offered by the importer
            job = fake_job('"dl.exe" --song "{artist} - {title}" --format aiff,flac -o .')
            self.assertEqual(a.plan_traktor_import(job["id"])["files"], [])
            # a template that accepts mp3: the existing mp3 is offered
            job = fake_job('"dl.exe" --song "{artist} - {title}" -o .')
            self.assertEqual(a.plan_traktor_import(job["id"])["files"], [mp3])
            # lossless template but the existing file is lossless: offered
            aiff = os.path.join(lib, "Some Missing Song - Artist X.aiff")
            with open(aiff, "wb") as fh:
                fh.write(b"x")
            a.cfg["command"] = '"dl.exe" --format aiff,flac {link}'
            files = a.find_existing_track_files(link, {"title": "Some Missing Song",
                                                       "artist": "Artist X",
                                                       "_command": a.cfg["command"]},
                                               lib, local_only=True)
            self.assertEqual(files, [aiff])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_result_files_parses_paths_with_spaces(self):
        # sockseek prints the *sender's* path (peer\..\Artist\...) with spaces,
        # "&" and brackets; the file lands in cwd by its base name
        fname = "Rueben & PHI NIX - In My Mind (Tom Finster Remix).flac"
        with open(os.path.join(self.lib, fname), "wb") as fh:
            fh.write(b"x")
        job = {"cwd": self.lib, "output": [
            f"[002] SongJob: downloading: In My Mind - Tom Finster Remix: peer\\..\\Artist\\{fname}",
            f"[002] SongJob: succeeded: In My Mind - Tom Finster Remix: peer\\..\\Artist\\{fname}",
        ]}
        self.assertEqual(self.app._result_files(job), [os.path.join(self.lib, fname)])

    def test_link_plan_finds_files_and_actions(self):
        # a missing Spotify track whose file is already in the playlist folder
        # (not in the collection yet) -> action "add"
        cwd = self.lib
        fname = "Some Missing Song - Artist X.aiff"
        with open(os.path.join(cwd, fname), "wb") as fh:
            fh.write(b"x")
        plan = self.app.plan_link_traktor_import("plA")
        self.assertEqual(plan["traktor_playlist"], "Big List / List")
        items = {i["spotify_id"]: i for i in plan["items"]}
        self.assertEqual(items["spMissing"]["action"], "add")
        self.assertTrue(items["spMissing"]["files"][0].endswith(fname))
        self.assertEqual(plan["addable"], 1)
        # nothing is written by the plan
        self.assertNotIn("Some Missing Song - Artist X", open(self.nml, encoding="utf-8").read())

    def test_import_refuses_while_traktor_is_open(self):
        code = "print('ok')"
        self.app.cfg["command"] = self._print_command(code)
        res = self.app.run_command("plA", "spMissing")
        self._wait_job(res["job_id"])
        orig = app_mod.App.__dict__["traktor_running"]
        app_mod.App.traktor_running = staticmethod(lambda: True)
        try:
            with self.assertRaises(ValueError) as ctx:
                self.app.import_job_to_traktor(res["job_id"])
            self.assertIn("Traktor", str(ctx.exception))
        finally:
            app_mod.App.traktor_running = orig

    def test_import_http_endpoint(self):
        fname = "Some Missing Song - Artist X.aiff"
        code = (f"import os;open({fname!r},'wb').write(b'x');print('ok')")
        httpd = server_mod.make_server(0, self.cfg_path)
        httpd.app.cfg["traktor_nml"] = self.nml.replace("\\", "/")
        httpd.app.cfg["playlists"] = self.app.cfg["playlists"]
        httpd.app.cfg["command"] = self._print_command(code)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"

        def post(path, body):
            req = urllib.request.Request(
                base + path, data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with _local_open(req) as r:
                return json.loads(r.read().decode("utf-8"))

        try:
            run = post("/api/run", {"playlist_id": "plA", "spotify_id": "spMissing"})
            job_id = run["job_id"]
            for _ in range(100):
                with _local_open(base + "/api/job?id=" + job_id) as r:
                    job = json.loads(r.read().decode("utf-8"))["job"]
                if job["status"] == "done":
                    break
                time.sleep(0.05)
            plan = post("/api/traktor/import", {"job_id": job_id})
            self.assertTrue(plan["ok"], plan)
            self.assertEqual(len(plan["added"]), 1)
            applied = post("/api/traktor/import", {"job_id": job_id, "apply": True,
                                                   "files": [plan["added"][0]["path"]]})
            self.assertTrue(applied["ok"], applied)
            self.assertEqual(applied["added_count"], 1)
            link = applied["overview"]["links"][0]
            self.assertEqual(link["traktor"]["tracks"], 5)
            self.assertNotIn("Some Missing Song",
                             {m["spotify"]["title"] for m in link["missing_rows"]})
            # unknown job -> 404
            try:
                post("/api/traktor/import", {"job_id": "nope"})
                self.fail("expected 404")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 404)
        finally:
            httpd.shutdown()
            httpd.server_close()


class TraktorLinkPlanTests(unittest.TestCase):
    """View tracks -> missing tab: add/fix ALL files on disk in one go."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="po-plan-")
        self.lib = os.path.join(self.tmp, "lib")
        os.makedirs(self.lib)
        self.files = ["01. Alpha.aiff"]
        for f in self.files:
            open(os.path.join(self.lib, f), "wb").write(b"x")
        self.nml = os.path.join(self.tmp, "collection.nml")
        open(self.nml, "w", encoding="utf-8").write(_nml_for_dir(self.lib, self.files, {
            "Big List": self.files}))
        self.cfg_path = os.path.join(self.tmp, "config.json")
        self._orig_token = app_mod.TOKEN_PATH
        self._orig_cache = app_mod.CACHE_DIR
        app_mod.TOKEN_PATH = os.path.join(self.tmp, "token.json")
        app_mod.CACHE_DIR = os.path.join(self.tmp, "cache")
        os.makedirs(app_mod.CACHE_DIR, exist_ok=True)
        self.app = app_mod.App(self.cfg_path)
        self.app.cfg["traktor_nml"] = self.nml.replace("\\", "/")
        self.app.cfg["playlists"] = [{"name": "One", "spotify": {"id": "plA", "name": "One"},
                                      "traktor": "Big List / List"}]
        with open(os.path.join(app_mod.CACHE_DIR, "plA.json"), "w", encoding="utf-8") as fh:
            json.dump({"id": "plA", "name": "One", "owner": "o", "total": 3, "tracks": [
                {"title": "Alpha", "artist": "Artist 1", "album": "A", "isrc": "", "spotify_id": "sp1",
                 "duration_ms": 1000, "image": ""},
                {"title": "Some Missing Song", "artist": "Artist X", "album": "B", "isrc": "",
                 "spotify_id": "spMissing", "duration_ms": 1000, "image": ""},
                {"title": "Collab", "artist": "First Artist, Second Artist, Third",
                 "artists": ["First Artist", "Second Artist", "Third"], "album": "C",
                 "isrc": "", "spotify_id": "spMulti", "duration_ms": 1000, "image": ""},
            ]}, fh)

    def tearDown(self):
        app_mod.TOKEN_PATH = self._orig_token
        app_mod.CACHE_DIR = self._orig_cache
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_plan_actions_and_apply_all(self):
        # spMissing: new file in the folder -> add; spMulti: file in the
        # collection+playlist but with wrong artist -> fix
        with open(os.path.join(self.lib, "Some Missing Song - Artist X.aiff"), "wb") as fh:
            fh.write(b"x")
        mine = os.path.join(self.lib, "Collab - First Artist.aiff")
        with open(mine, "wb") as fh:
            fh.write(b"x")
        import traktor_import as ti
        ti.import_many(self.nml, "Big List / List", [(mine, {"title": "Collab", "artist": "14"})])
        self.app.refresh(force=True)
        plan = self.app.plan_link_traktor_import("plA")
        items = {i["spotify_id"]: i for i in plan["items"]}
        self.assertEqual(items["spMissing"]["action"], "add")
        self.assertEqual(items["spMulti"]["action"], "fix")
        self.assertEqual(plan["addable"], 1)
        # the fixture's own "01. Alpha.aiff" (entry "Track 1") is a fix too
        self.assertGreaterEqual(plan["fixable"], 1)
        before = open(self.nml, encoding="utf-8").read()
        res = self.app.import_link_to_traktor("plA")
        self.assertEqual(res.get("error"), "")
        self.assertEqual(res["added_to_playlist_count"], 1)
        self.assertGreaterEqual(res["fixed_metadata"], 1)
        after = self.app.overview()["links"][0]
        missing = {m["spotify"]["title"] for m in after["missing_rows"]}
        self.assertNotIn("Some Missing Song", missing)
        self.assertNotIn("Collab", missing)
        self.assertNotEqual(before, open(self.nml, encoding="utf-8").read())
        res2 = self.app.import_link_to_traktor("plA")
        self.assertEqual(res2["added_to_playlist_count"], 0)
        self.assertEqual(res2["fixed_metadata"], 0)

    def test_plan_http_apply(self):
        with open(os.path.join(self.lib, "Some Missing Song - Artist X.aiff"), "wb") as fh:
            fh.write(b"x")
        httpd = server_mod.make_server(0, self.cfg_path)
        httpd.app.cfg["traktor_nml"] = self.nml.replace("\\", "/")
        httpd.app.cfg["playlists"] = self.app.cfg["playlists"]
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"

        def post(path, body):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            with _local_open(req) as r:
                return json.loads(r.read().decode("utf-8"))
        try:
            plan = post("/api/traktor/import", {"playlist_id": "plA"})
            self.assertTrue(plan["ok"], plan)
            self.assertEqual(plan["addable"], 1)
            items = [{"spotify_id": i["spotify_id"], "files": i["files"]}
                     for i in plan["items"] if i["action"] in ("add", "fix")]
            res = post("/api/traktor/import", {"playlist_id": "plA", "apply": True, "items": items})
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["added_to_playlist_count"], 1)
            missing = {m["spotify"]["title"] for m in res["overview"]["links"][0]["missing_rows"]}
            self.assertNotIn("Some Missing Song", missing)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_plan_rejects_wrong_artist_file(self):
        # a file for a DIFFERENT track that shares a title prefix must not be picked
        with open(os.path.join(self.lib, "01. Friction vs. Jonny L - Back to Your Roots 2021.aiff"), "wb") as fh:
            fh.write(b"x")
        plan = self.app.plan_link_traktor_import("plA")
        for it in plan["items"]:
            if it["action"] != "none":
                self.assertNotIn("Back to Your Roots", it["files"][0])

    def test_plan_lists_nothing_when_no_files(self):
        # only the fixture's own "01. Alpha.aiff" is on disk (title "Track 1"
        # in the NML -> a metadata fix); the other missing tracks have none
        plan = self.app.plan_link_traktor_import("plA")
        self.assertEqual(plan["addable"], 0)
        actions = {i["spotify_id"]: i["action"] for i in plan["items"]}
        self.assertEqual(actions["spMissing"], "none")
        self.assertEqual(actions["spMulti"], "none")




if __name__ == "__main__":
    unittest.main(verbosity=2)


