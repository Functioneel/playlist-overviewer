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


if __name__ == "__main__":
    unittest.main(verbosity=2)
