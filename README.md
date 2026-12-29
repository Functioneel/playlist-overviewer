# Playlist Overviewer

Local web app that shows an overview of your **Spotify playlists** and compares
them against **Traktor playlists** (`collection.nml`) to answer one question:

> Which Traktor playlist is missing the most Spotify tracks?

```powershell
python src/server.py          # → http://127.0.0.1:5173
```

No dependencies beyond the Python standard library (3.10+).

---

## 1. One-time Spotify setup (~2 minutes)

The app uses the **Spotify Web API** (Authorization Code + PKCE) to read your
playlists.  It needs a Spotify *app* (Client ID) — no client secret is stored.

1. Open <https://developer.spotify.com/dashboard> and click **Create app**
   (name/description are free-form; the app owner's account must be Spotify
   **Premium**).
2. Under **Redirect URIs** add exactly this address:

   ```
   http://127.0.0.1:5173/callback
   ```

   Use the loopback IP `127.0.0.1`, **not** `localhost` — Spotify rejects
   `localhost` redirect URIs.  The port is whatever `port` is set to in
   `config.json` (default 5173).
3. Tick the developer terms, **Save**, then open the app and copy its
   **Client ID**.
4. In Playlist Overviewer: **Settings → Spotify Web API**, paste the Client ID,
   **Save**, then **Connect Spotify**.  A Spotify login window opens; approve
   the request, the window closes itself, and the playlist list is now
   available.  The access/refresh tokens are stored in
   `cache/spotify/token.json`.

Notes:

* The app stores only playlist metadata (track name, artist, album, ISRC,
  duration) and only reads public/private playlist contents — it cannot
  modify anything on your account.
* Refresh tokens last up to 6 months; when they expire just click
  **Connect Spotify** again.
* You can also set the client id via the `SPOTIFY_CLIENT_ID` environment
  variable instead of the settings box.

## 2. Traktor side

Set the path to your `collection.nml` in **Settings** (the default guess is the
first `collection.nml` found under `~/Documents/Native Instruments/`).  The
file is re-read whenever it changes on disk.

## 3. Linking playlists

Click **Link a playlist**:

* **Spotify playlist** — pick from your library (the `<select>` list, with a
  filter box for large libraries), or **paste a Spotify playlist link/ID**
  and click **Load** (works for any public playlist too).
* **Traktor playlist** — pick from the flattened `folder / name` tree of the
  loaded `collection.nml` (filter box included).
* Optionally give it a display name, then **Link & compare**.

Each link is saved in `config.json`:

```json
{
  "name": "Friday Set",
  "spotify": {"id": "abcdefghijklmnopqrstuv", "name": "Friday Set"},
  "traktor": "Folder / Subfolder / Playlist"
}
```

Links are keyed by Spotify playlist id — linking the same playlist again
replaces the old link.

## What the numbers mean

* **Matched** — a Spotify track that matched a track in the linked Traktor
  playlist (the Traktor playlist's own entries are the search space).
* **Missing** — Spotify tracks with no match in that Traktor playlist: the
  tracks you still have to get.
* **Extra in Traktor** — tracks in the playlist that are not in the Spotify
  playlist.
* **Coverage** — matched / Spotify tracks.
* Cards and the summary are sorted by **most missing first**, so the playlist
  that needs the most downloading is on top.

Matching is fuzzy (title similarity + artist tokens + duration when both
sides have it, and it understands `Artist - Title` vs bare-title difference).
The detail view shows the match score for every matched pair.

## Buttons

| Button | What it does |
|---|---|
| **Refresh** | Re-reads `collection.nml` and re-renders the overview (uses cached Spotify data). |
| **Refresh Spotify** | Re-fetches every linked Spotify playlist from the API (overwrites cached snapshots). |
| *card* → Refresh Spotify | Same, for one playlist only. |
| *card* → View tracks | Missing / Matched / Extra tables for the playlist. |
| *card* → Edit link | Change the Traktor playlist (or the display name) of a link. |
| *card* → Unlink | Remove the link from `config.json`. |

Spotify API responses are cached per playlist in `cache/spotify/<id>.json`, so
the overview works without hitting the API (and offline) until you click
Refresh Spotify.

## Files

```
src/server.py      HTTP server + JSON API + OAuth callback
src/app.py         config, comparison logic (links, matching, overview)
src/spotify.py     Spotify Web API client (PKCE auth, token refresh, paging, cache)
src/match.py       fuzzy track matcher
src/parse.py       Traktor NML / playlist file parsers
static/            web UI (no build step)
config.json        port, collection path, client id, linked playlists
cache/spotify/     tokens and per-playlist snapshots (ignored by git)
```

### API reference (if you want to script it)

```
GET  /api/overview                 comparison for all links + summary
GET  /api/state                    collection + Spotify connection + playlist lists
POST /api/config                   {traktor_nml?, spotify_client_id?, playlists?, port?}
POST /api/links                    {link: {name, spotify:{id}, traktor}}  /  {link, replace_index}
POST /api/links/delete             {key: <spotify id>}
POST /api/spotify/auth/start       {authorize_url, redirect_uri}
GET  /api/spotify/playlists        your library playlists (API)
GET  /api/spotify/playlist?id=…    cached playlist (+ ?refresh=1 to fetch)
POST /api/spotify/refresh          {id} → re-fetch one playlist
POST /api/spotify/auth/disconnect
GET  /callback                     OAuth redirect target (Spotify → here)
```

## Tests

```powershell
python test/run_tests.py      # all tests, stdlib only (mock Spotify API, no credentials)
```
