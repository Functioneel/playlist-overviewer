"""End-to-end API tests: run the real HTTP server on an ephemeral port with a
mocked Spotify API (no network, no credentials), and exercise the endpoints."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
