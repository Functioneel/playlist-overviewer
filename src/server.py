"""Tiny stdlib HTTP server: JSON API + static web front end."""

from __future__ import annotations

import json
import os
import sys
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from app import App, DEFAULT_CONFIG, parse_playlist_id  # noqa: E402
from spotify import SpotifyError  # noqa: E402

STATIC_DIR = os.path.join(ROOT, "static")
MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def _jsonable(obj):
    """Dataclasses / sets / Paths -> plain JSON types."""
    if hasattr(obj, "__dataclass_fields__"):
        import dataclasses
        return {f.name: _jsonable(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, set):
        return sorted(_jsonable(v) for v in obj)
    if isinstance(obj, os.PathLike):
        return str(obj)
    return obj


class Handler(BaseHTTPRequestHandler):
    server_version = "PlaylistOverviewer/2.0"
    app: App

    # -- plumbing ----------------------------------------------------------
    def log_message(self, fmt, *args):  # quieter logs
        if os.environ.get("OVERVIEWER_QUIET"):
            return
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code: int, body: bytes, content_type: str = "application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data, code: int = 200):
        self._send(code, json.dumps(_jsonable(data), ensure_ascii=False).encode("utf-8"))

    def _error(self, message: str, code: int = 400):
        self._json({"error": message}, code)

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def _spotify_error(self, exc: SpotifyError):
        self._json({"error": str(exc), "status": exc.status,
                    "reason": exc.reason, "retry_after": exc.retry_after}, 200)

    # -- routing -----------------------------------------------------------
    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/api/state":
                self._json(self.app.sources_info())
            elif path == "/api/overview":
                self._json(self.app.overview())
            elif path == "/api/browse":
                self._json(self.app.browse(query.get("path", [""])[0]))
            elif path == "/api/preview":
                self._json(self.app.preview_source(query.get("path", [""])[0]))
            elif path == "/api/config":
                self._json(self.app.cfg)
            elif path == "/api/spotify/auth/status":
                self._json(self.app.spotify_auth.status())
            elif path == "/api/spotify/playlists":
                self._spotify_playlists()
            elif path == "/api/spotify/playlist":
                self._spotify_playlist(query.get("id", [""])[0],
                                       refresh=query.get("refresh", [""])[0] == "1")
            elif path == "/api/spotify/folders":
                self._spotify_folders(refresh=query.get("refresh", [""])[0] == "1")
            elif path in ("/api/jobs", "/api/queue"):
                self._json({"ok": True, "jobs": self.app.list_jobs()})
            elif path == "/api/job":
                job = self.app.get_job(query.get("id", [""])[0])
                if job is None:
                    self._error("job not found", 404)
                else:
                    self._json({"ok": True, "job": self.app._job_public(job)})
            elif path == "/callback":
                self._oauth_callback(query)
            elif path.startswith("/api/"):
                self._error("unknown endpoint", 404)
            else:
                self._static(path)
        except SpotifyError as exc:
            self._spotify_error(exc)
        except Exception as exc:  # noqa: BLE001
            self._error(f"{type(exc).__name__}: {exc}", 500)

    do_HEAD = do_GET

    def do_POST(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._body()
        try:
            if path == "/api/config":
                cfg = self.app.update_config(body)
                self.app.refresh(force=True)
                self._json({"ok": True, "config": cfg, "state": self.app.sources_info()})
            elif path == "/api/refresh":
                self.app.reload_config()
                self.app.refresh(force=True)
                self._json({"ok": True, "overview": self.app.overview()})
            elif path == "/api/links":
                self._add_link(body)
            elif path == "/api/links/delete":
                self._delete_link(body)
            elif path == "/api/compare":
                self._json(self.app.compare_link(body.get("link") or body))
            elif path == "/api/spotify/auth/start":
                self._spotify_auth_start()
            elif path == "/api/spotify/auth/disconnect":
                self.app.spotify_auth.disconnect()
                self._json({"ok": True, "status": self.app.spotify_auth.status()})
            elif path == "/api/spotify/refresh":
                self._spotify_refresh(body)
            elif path == "/api/spotify/search":
                self._spotify_search(body)
            elif path == "/api/spotify/add":
                self._spotify_add(body)
            elif path == "/api/extras/ignore":
                self._extras_ignore(body)
            elif path == "/api/extras/merge":
                self._extras_merge(body)
            elif path == "/api/extras/ignore_missing":
                self._extras_ignore_missing(body)
            elif path == "/api/order":
                self._save_order(body)
            elif path == "/api/sort":
                self._save_sort(body)
            elif path == "/api/missing_height":
                self._save_missing_height(body)
            elif path == "/api/run":
                self._run_command(body)
            elif path == "/api/traktor/import":
                self._traktor_import(body)
            elif path == "/api/commands/save":
                self._command_save(body)
            elif path == "/api/commands/delete":
                self._command_delete(body)
            elif path == "/api/commands/activate":
                self._command_activate(body)
            else:
                self._error("unknown endpoint", 404)
        except SpotifyError as exc:
            self._spotify_error(exc)
        except KeyError as exc:
            self._error(f"not found: {exc}", 404)
        except Exception as exc:  # noqa: BLE001
            self._error(f"{type(exc).__name__}: {exc}", 500)

    def _static(self, path: str):
        if path in ("/", ""):
            path = "/index.html"
        rel = urllib.parse.unquote(path).lstrip("/")
        full = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not os.path.abspath(full).startswith(os.path.abspath(STATIC_DIR)):
            self._error("forbidden", 403)
            return
        if not os.path.isfile(full):
            self._error("not found", 404)
            return
        with open(full, "rb") as fh:
            data = fh.read()
        ext = os.path.splitext(full)[1].lower()
        self._send(200, data, MIME.get(ext, "application/octet-stream"))

    # -- spotify endpoints ---------------------------------------------------
    def _spotify_playlists(self):
        auth = self.app.spotify_auth
        if not auth.authorized():
            self._json({"connected": False, "playlists": [],
                        "error": "Not connected to Spotify"})
            return
        try:
            items = self.app.spotify.list_playlists()
        except SpotifyError as exc:
            self._json({"connected": True, "playlists": [], "error": str(exc),
                        "status": exc.status, "reason": exc.reason})
            return
        self._json({"connected": True, "playlists": items})

    def _spotify_playlist(self, playlist_id: str, refresh: bool = False):
        pid = parse_playlist_id(playlist_id) or playlist_id
        try:
            if refresh:
                pl = self.app.refresh_spotify_playlist(pid)
                source = "api"
            else:
                pl = self.app.spotify.fetch_playlist(pid, use_cache=True)
                source = "cache"
        except SpotifyError as exc:
            self._json({"ok": False, "id": pid, "error": str(exc),
                        "status": exc.status, "reason": exc.reason,
                        "retry_after": exc.retry_after, "cached": None})
            return
        self._json({
            "ok": True, "id": pl.id, "name": pl.name, "owner": pl.owner,
            "total": pl.total, "fetched_at": pl.fetched_at, "image": pl.image,
            "source": source,
            "tracks": pl.tracks,
        })

    def _spotify_refresh(self, body: dict):
        pid = parse_playlist_id(str(body.get("id") or "")) or str(body.get("id") or "")
        if not pid:
            self._error("missing playlist id")
            return
        try:
            pl = self.app.refresh_spotify_playlist(pid)
        except SpotifyError as exc:
            self._json({"ok": False, "error": str(exc), "status": exc.status,
                        "reason": exc.reason, "retry_after": exc.retry_after})
            return
        self._json({"ok": True, "id": pl.id, "name": pl.name, "total": pl.total,
                    "tracks": len(pl.tracks), "fetched_at": pl.fetched_at})

    def _spotify_search(self, body: dict):
        query = str(body.get("q") or "").strip()
        if not query:
            self._json({"ok": True, "results": []})
            return
        try:
            limit = int(body.get("limit") or 10)
        except (TypeError, ValueError):
            limit = 10
        try:
            results = self.app.search_tracks(query, limit=limit)
        except SpotifyError as exc:
            self._json({"ok": False, "error": str(exc), "status": exc.status,
                        "reason": exc.reason, "results": []})
            return
        self._json({"ok": True, "query": query, "results": results})

    def _spotify_add(self, body: dict):
        playlist_id = str(body.get("playlist_id") or "")
        track_id = str(body.get("spotify_id") or "")
        if not playlist_id or not track_id:
            self._error("playlist_id and spotify_id are required")
            return
        try:
            res = self.app.add_spotify_track(playlist_id, track_id)
        except SpotifyError as exc:
            self._json({"ok": False, "error": str(exc), "status": exc.status,
                        "reason": exc.reason, "retry_after": exc.retry_after})
            return
        except ValueError as exc:
            self._error(str(exc))
            return
        self._json({"ok": True, "added": res, "overview": self.app.overview()})

    def _extras_ignore(self, body: dict):
        try:
            playlist_id = str(body.get("playlist_id") or "")
            traktor_key = str(body.get("traktor_key") or "")
            ignore = bool(body.get("ignore", True))
            if not playlist_id or not traktor_key:
                self._error("playlist_id and traktor_key are required")
                return
            self.app.ignore_extra(playlist_id, traktor_key, ignore)
        except KeyError as exc:
            self._error(str(exc), 404)
            return
        self._json({"ok": True, "overview": self.app.overview()})

    def _extras_merge(self, body: dict):
        try:
            playlist_id = str(body.get("playlist_id") or "")
            traktor_key = str(body.get("traktor_key") or "")
            target = body.get("spotify_id")
            if not playlist_id or not traktor_key:
                self._error("playlist_id and traktor_key are required")
                return
            self.app.merge_extra(playlist_id, traktor_key, str(target) if target else None)
        except KeyError as exc:
            self._error(str(exc), 404)
            return
        self._json({"ok": True, "overview": self.app.overview()})

    def _extras_ignore_missing(self, body: dict):
        try:
            playlist_id = str(body.get("playlist_id") or "")
            spotify_track_id = str(body.get("spotify_id") or "")
            ignore = bool(body.get("ignore", True))
            if not playlist_id or not spotify_track_id:
                self._error("playlist_id and spotify_id are required")
                return
            self.app.ignore_missing(playlist_id, spotify_track_id, ignore)
        except KeyError as exc:
            self._error(str(exc), 404)
            return
        except ValueError as exc:
            self._error(str(exc))
            return
        self._json({"ok": True, "overview": self.app.overview()})

    def _spotify_folders(self, refresh: bool = False):
        try:
            data = self.app.spotify_folders(refresh=refresh)
        except Exception as exc:  # noqa: BLE001 - surfaced in the UI
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}",
                        "folders": [], "pinned": []})
            return
        self._json(data)

    def _save_order(self, body: dict):
        order = body.get("order")
        if not isinstance(order, list):
            self._error("order must be a list of spotify ids")
            return
        self.app.set_order([str(o) for o in order])
        self._json({"ok": True, "overview": self.app.overview()})

    def _save_sort(self, body: dict):
        key = str(body.get("key") or "missing")
        direction = str(body.get("dir") or "desc")
        if direction not in ("asc", "desc"):
            direction = "desc"
        self.app.set_sort(key, direction)
        self._json({"ok": True, "sort": self.app.cfg.get("sort")})

    def _save_missing_height(self, body: dict):
        height = self.app.set_missing_height(body.get("height"))
        self._json({"ok": True, "missing_height": height})

    def _command_save(self, body: dict):
        name = str(body.get("name") or "")
        command = str(body.get("command") or "")
        old_name = body.get("old_name")
        try:
            res = self.app.save_command_template(name, command,
                                                 str(old_name) if old_name else None)
        except ValueError as exc:
            self._error(str(exc))
            return
        self._json({**res, "state": self.app.sources_info()})

    def _command_delete(self, body: dict):
        name = str(body.get("name") or "")
        try:
            res = self.app.delete_command_template(name)
        except KeyError as exc:
            self._error(str(exc), 404)
            return
        self._json({**res, "state": self.app.sources_info()})

    def _command_activate(self, body: dict):
        name = str(body.get("name") or "")
        try:
            res = self.app.activate_command_template(name)
        except KeyError as exc:
            self._error(str(exc), 404)
            return
        self._json({**res, "state": self.app.sources_info()})

    def _traktor_import(self, body: dict):
        """Plan or apply the "add / fix in Traktor" step.

        Two modes:
        * ``{job_id}`` — one finished command's downloaded file(s);
        * ``{playlist_id}`` — everything for a linked playlist: every missing
          track whose file is on disk (plan: ``items`` with action
          add/fix/ok/none; with ``apply: true`` and optional ``items`` it is
          all applied in one edit).
        ``apply: true`` writes collection.nml (one backup, Traktor must be closed).
        """
        job_id = str(body.get("job_id") or "")
        playlist_id = str(body.get("playlist_id") or "")
        try:
            if playlist_id and not job_id:
                if body.get("apply"):
                    items = body.get("items")
                    if items is not None and not isinstance(items, list):
                        self._error("items must be a list")
                        return
                    ok = self.app.import_link_to_traktor(playlist_id, items)
                    self._json({**ok, "ok": True, "overview": self.app.overview()})
                else:
                    self._json({"ok": True, **self.app.plan_link_traktor_import(playlist_id)})
                return
            if not job_id:
                self._error("job_id or playlist_id is required")
                return
            if body.get("apply"):
                ok = self.app.import_job_to_traktor(
                    job_id, [str(f) for f in body.get("files") or []] or None)
                self._json({**ok, "ok": True, "overview": self.app.overview()})
            else:
                self._json({"ok": True, **self.app.plan_traktor_import(job_id)})
        except KeyError as exc:
            self._error(str(exc), 404)
        except ValueError as exc:
            self._json({"ok": False, "error": str(exc)})

    def _run_command(self, body: dict):
        playlist_id = str(body.get("playlist_id") or "")
        spotify_track_id = str(body.get("spotify_id") or "")
        if not playlist_id or not spotify_track_id:
            self._error("playlist_id and spotify_id are required")
            return
        try:
            res = self.app.run_command(playlist_id, spotify_track_id)
        except KeyError as exc:
            self._error(str(exc), 404)
            return
        except ValueError as exc:
            self._json({"ok": False, "error": str(exc)})
            return
        self._json(res)

    def _spotify_auth_start(self):
        redirect_uri = self.app.redirect_uri()
        url = self.app.spotify_auth.start(redirect_uri)
        # loopback IP so the session cookie-less OAuth state check on /callback
        # and the port both match what is registered in the Spotify dashboard
        self._json({"ok": True, "authorize_url": url, "redirect_uri": redirect_uri})

    def _oauth_callback(self, query: dict):
        q = {k: v[0] for k, v in query.items()}
        error = q.get("error")
        if error:
            self._send(400, _oauth_page(error, q.get("error_description") or "").encode("utf-8"),
                       "text/html; charset=utf-8")
            return
        code = q.get("code", "")
        state = q.get("state", "")
        if not code or not state:
            self._send(400, _oauth_page("Missing code/state").encode("utf-8"), "text/html; charset=utf-8")
            return
        try:
            self.app.spotify_auth.handle_callback(code, state)
        except SpotifyError as exc:
            self._send(400, _oauth_page(str(exc)).encode("utf-8"), "text/html; charset=utf-8")
            return
        self._send(200, _oauth_page("").encode("utf-8"), "text/html; charset=utf-8")

    # -- link endpoints ----------------------------------------------------
    def _add_link(self, body: dict):
        link = body.get("link") or body
        pls = self.app.cfg.setdefault("playlists", [])
        sp = link.get("spotify") or {}
        sp_id = parse_playlist_id(str(sp.get("id") or ""))
        if not sp_id:
            self._error("A Spotify playlist id (or link) is required")
            return
        name = str(link.get("name") or sp.get("name") or sp_id).strip() or sp_id
        new_link = {
            "name": name,
            "spotify": {"id": sp_id, "name": str(sp.get("name") or "")},
            "traktor": str(link.get("traktor") or ""),
        }
        # keep manual decisions (merges / ignored extras / ignored missing / command)
        for existing in pls:
            if self.app.link_key(existing) == sp_id:
                for keep in ("merges", "ignored_extras", "ignored_missing", "command"):
                    if existing.get(keep):
                        new_link[keep] = existing[keep]
                break
        for i, existing in enumerate(pls):
            if self.app.link_key(existing) == sp_id:
                pls[i] = new_link
                break
        else:
            if link.get("replace_index") is not None:
                try:
                    pls[int(link["replace_index"])] = new_link
                except (IndexError, ValueError):
                    pls.append(new_link)
            else:
                pls.append(new_link)
        self.app.update_config({"playlists": pls})
        self._json({"ok": True, "overview": self.app.overview()})

    def _delete_link(self, body: dict):
        key = body.get("key") or self.app.link_key(body.get("link") or body)
        pls = [l for l in self.app.cfg.get("playlists", []) if self.app.link_key(l) != key]
        self.app.update_config({"playlists": pls})
        self._json({"ok": True, "overview": self.app.overview()})


def _oauth_page(message: str = "", detail: str = "") -> str:
    """Tiny page shown in the popup/redirect after the Spotify authorization."""
    if message:
        title = "Spotify connection failed"
        body = (f"<p><strong>{_h(message)}</strong></p>"
                + (f"<p>{_h(detail)}</p>" if detail else "")
                + "<p>You can close this window and try again.</p>")
    else:
        title = "Spotify connected"
        body = ("<p>You can close this window and go back to Playlist Overviewer.</p>"
                "<p>The playlist lists will load automatically.</p>")
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>" + title + "</title>"
        "<style>body{font-family:Segoe UI,system-ui,sans-serif;background:#0c0f14;color:#e8ecf3;"
        "display:flex;align-items:center;justify-content:center;height:100vh;margin:0}"
        "div{background:#171c25;border:1px solid #2a3140;border-radius:12px;padding:24px 28px;max-width:460px}"
        "h1{font-size:18px;margin:0 0 8px}p{margin:6px 0;color:#8b95a7;font-size:14px}"
        "a{color:#6ea8fe}</style></head><body><div><h1>" + _h(title) + "</h1>" + body +
        "<script>if(window.opener){window.opener.postMessage({type:'po-spotify-auth'});"
        "setTimeout(function(){window.close()},900)}else{"
        "document.body.insertAdjacentHTML('beforeend','<p><a href=\"/\">Open Playlist Overviewer</a></p>')}"
        "</script></div></body></html>"
    )


def _h(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def make_server(port: int, config_path: str = DEFAULT_CONFIG) -> ThreadingHTTPServer:
    # Bind first so the app knows the real port (matters for port 0 and for
    # the redirect URI printed to / shown by the UI).
    class Bound(Handler):
        pass

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Bound)
    actual_port = httpd.server_address[1]
    app = App(config_path, port=actual_port)
    Bound.app = app
    httpd.app = app  # type: ignore[attr-defined]
    return httpd


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="Playlist Overviewer web app")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--no-open", action="store_true")
    args = ap.parse_args()

    app = App(args.config)
    port = args.port or int(app.cfg.get("port") or 5173)
    httpd = make_server(port, args.config)
    url = f"http://127.0.0.1:{port}"
    print(f"Playlist Overviewer: {url}  (config: {args.config})")
    print(f"Spotify redirect URI to register in the dashboard: {url}/callback")
    print("Ctrl+C to stop.")
    if not args.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
