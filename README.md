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

* The app reads playlist metadata (track name, artist, album, ISRC, duration,
  cover image) and — when you explicitly click **＋ Spotify** on an extra
  track — it can search the catalog and add that track to one of your
  playlists.  Those are the only writes it ever does.
* Adding to a playlist needs the `playlist-modify-private` /
  `playlist-modify-public` scopes.  If you connected before these scopes were
  added, click **Connect Spotify** again to re-authorise.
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
  "traktor": "Folder / Subfolder / Playlist",
  "folder": "DnB",
  "ignored_extras": ["X:/:Music/:_Lib/:some-extra.mp3"],
  "merges": {"X:/:Music/:_Lib/:Some File.aiff": "abcdefghijklmnopqrstuv"}
}
```

Only `name`, `spotify.id` and `traktor` are required; `folder`,
`ignored_extras` and `merges` are added by the extras/folder features.
Links are keyed by Spotify playlist id — linking the same playlist again
replaces the old link (its manual merges/ignores are kept).

## What the numbers mean

* **Matched** — a Spotify track that matched a track in the linked Traktor
  playlist (the Traktor playlist's own entries are the search space).
* **Missing** — Spotify tracks with no match in that Traktor playlist: the
  tracks you still have to get.  The cards show them as a compact list with
  album thumbnails (click one or “+N more” to open the full detail view).
* **Extra in Traktor** — tracks in the playlist that are not in the Spotify
  playlist.  Each can be ignored, merged or added to Spotify (see below).
* **Ignored** — extras you marked as fine; they are no longer counted.
* **Coverage** — matched / Spotify tracks.

Matching is fuzzy (title similarity + artist tokens + duration when both
sides have it, and it understands `Artist - Title` vs bare-title difference).
The detail view shows the match score for every matched pair.

## Sorting and own order

The toolbar above the cards has a **Sort** picker:

| Sort option | Order |
|---|---|
| Missing tracks | most missing first (default) |
| Missing % | highest missing share first |
| Coverage % | lowest coverage first |
| Extra in Traktor | most extras first |
| Spotify tracks / In Traktor | biggest playlists first |
| Name (A–Z) | alphabetical |
| Folder | grouped by folder name |
| **Own order** | the order you arranged yourself |

The ↓/↑ button flips the direction.  The choice is remembered in
`config.json` (`"sort": {"key": ..., "dir": ...}`).

With **Own order** selected, every card gets ↑ / ↓ buttons — move playlists
around as you like.  That order is stored in `config.json` (`"order": [...]`).

## Folders

Spotify's Web API does not expose playlist folders, so the app keeps its own:
folders group the *linked* playlists on the overview.

* In **Link a playlist / Edit link**: pick a folder or type a new folder name
  next to the select.
* **Manage…** (next to the Folder filter) creates, renames and deletes
  folders.  Deleting a folder keeps its playlists linked and moves them to
  the root.
* The **Folder** filter in the toolbar shows only the playlists of one folder.
  Cards carry a 📁 chip with their folder.

## Extras: ignore, merge, add to Spotify

Open a playlist's **View tracks** → **Extra in Traktor** tab.  Every extra
row has three actions:

* **Ignore** — the extra is fine (it belongs to the playlist on purpose):
  it disappears from the extra count and is listed under “Ignored extras”
  where you can **Un-ignore** it.
* **Merge…** — pick the Spotify track this Traktor track corresponds to (for
  example a remix titled differently).  The pair then counts as **matched**
  (shown with a “merged” chip in the Matched tab); the Spotify track is no
  longer missing.  Merging again with the same extra replaces the target.
* **＋ Spotify** — searches the Spotify catalog for the extra's title/artist.
  Every result shows a **title & artist check** (✓ match / ~ close / ✗
  different), and you must tick “I checked that title and artist are
  correct” before the track is added to the linked Spotify playlist.  After
  adding, the playlist snapshot is refreshed automatically.

These choices are stored on the link in `config.json`
(`"ignored_extras": [...]`, `"merges": {"<traktor key>": "<spotify id>"}`).

## Buttons

| Button | What it does |
|---|---|
| **Refresh** | Re-reads `collection.nml` and re-renders the overview (uses cached Spotify data). |
| **Refresh Spotify** | Re-fetches every linked Spotify playlist from the API (overwrites cached snapshots). |
| *card* → Refresh Spotify | Same, for one playlist only. |
| *card* → View tracks | Missing (thumbnail list) / Matched / Extra tables for the playlist. |
| *card* → Edit link | Change the Traktor playlist, display name or folder of a link. |
| *card* → Unlink | Remove the link from `config.json`. |
| *card* → ↑ / ↓ | Shown in **Own order** mode: move the playlist. |

Spotify API responses are cached per playlist in `cache/spotify/<id>.json`, so
the overview works without hitting the API (and offline) until you click
Refresh Spotify.  The cache also stores each track's album image URL for the
thumbnail lists.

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
GET  /api/overview                 comparison for all links + summary + folders/sort/order
GET  /api/state                    collection + Spotify connection + playlist lists
POST /api/config                   {traktor_nml?, spotify_client_id?, playlists?, port?}
POST /api/links                    {link: {name, spotify:{id}, traktor, folder}}  /  {link, replace_index}
POST /api/links/delete             {key: <spotify id>}
POST /api/order                    {order: [<spotify id>, ...]}       own order
POST /api/sort                     {key, dir}                         sort option
POST /api/folders                  {folders: [name, ...]}           set the folder list
POST /api/folders/rename           {old, new}  (new "" deletes; links move to root)
POST /api/extras/ignore            {playlist_id, traktor_key, ignore: true|false}
POST /api/extras/merge             {playlist_id, traktor_key, spotify_id|null}
POST /api/spotify/auth/start       {authorize_url, redirect_uri}
GET  /api/spotify/playlists        your library playlists (API)
GET  /api/spotify/playlist?id=…    cached playlist (+ ?refresh=1 to fetch)
POST /api/spotify/refresh          {id} → re-fetch one playlist
POST /api/spotify/search           {q, limit} → track results with id/artist/album/image
POST /api/spotify/add              {playlist_id, spotify_id} → adds the track, refreshes
POST /api/spotify/auth/disconnect
GET  /callback                     OAuth redirect target (Spotify → here)
```

## Tests

```powershell
python test/run_tests.py      # all tests, stdlib only (mock Spotify API, no credentials)
```
