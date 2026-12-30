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

* **Spotify playlist** — a tree of your **real Spotify folders** (see below):
  the folders pinned in your Spotify library are on top (📌 Pinned), then your
  library tree, then any playlists that are not in a folder. Click a folder
  to expand it, type in the filter box to search, or **paste a Spotify
  playlist link/ID** and click **Load** (works for any public playlist too).
* **Traktor playlist** - a tree of the loaded `collection.nml`'s playlist
  folders (collapsible, with playlist counts; a folder holds its playlists
  and sub-folders), a filter box, and the top-level playlists.  The selected
  playlist's folders open automatically when editing a link.
* Optionally give it a display name, then **Link & compare**.

Each link is saved in `config.json`:

```json
{
  "name": "Friday Set",
  "spotify": {"id": "abcdefghijklmnopqrstuv", "name": "Friday Set"},
  "traktor": "Folder / Subfolder / Playlist",
  "ignored_extras": ["X:/:Music/:_Lib/:some-extra.mp3"],
  "ignored_missing": ["abcdefghijklmnopqrstuv"],
  "merges": {"X:/:Music/:_Lib/:Some File.aiff": "abcdefghijklmnopqrstuv"}
}
```

Only `name`, `spotify.id` and `traktor` are required; `ignored_extras`,
`ignored_missing` and `merges` are added by the ignore/merge features.
Links are keyed by Spotify playlist id — linking the same playlist again
replaces the old link (its manual merges/ignores are kept).

## What the numbers mean

* **Matched** — a Spotify track that matched a track in the linked Traktor
  playlist (the Traktor playlist's own entries are the search space).
* **Missing** — Spotify tracks with no match in that Traktor playlist: the
  tracks you still have to get.  The cards show them as a list with album
  thumbnails: click the header to **collapse** it (remembered per playlist),
  click a track for the full detail view.  Every card's list has the **same
  height**, set with the **List height** box in the toolbar or by dragging
  any list's bottom edge (all lists follow; saved in `config.json` as
  `missing_height`).  In **View tracks → Missing** every track has a
  **▶ Run** button (see "Running a command for a missing track") and an
  **Ignore** button: an ignored track is no longer counted as missing and no
  longer hurts the coverage percentage (un-ignore it from the "Ignored
  missing" section below the list).
* **Extra in Traktor** — tracks in the playlist that are not in the Spotify
  playlist.  Each can be ignored, merged or added to Spotify (see below).
* **Ignored** — extras you marked as fine; they are no longer counted.
* **Coverage** — matched / Spotify tracks that are not ignored.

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
| **Own order** | the order you arranged yourself |

The ↓/↑ button flips the direction.  The choice is remembered in
`config.json` (`"sort": {"key": ..., "dir": ...}`).

With **Own order** selected, every card gets ↑ / ↓ buttons — move playlists
around as you like.  That order is stored in `config.json` (`"order": [...]`).

## Spotify folders in the link picker

The Spotify **Web API does not expose playlist folders** (or the pinned
items) — they only exist in the Spotify desktop app's "Your Library" tree.
That tree (the *rootlist*) is cached locally by the Spotify desktop app in a
LevelDB database under its user data, together with the pinned markers.
The app reads those files directly (stdlib only — a small LevelDB table
reader + snappy decoder, see `src/spotify_folders.py`), so no cookie, token
or extra API call is needed.

* Looked for in `%LOCALAPPDATA%\Spotify\Users\<user>-user\primary.ldb` on
  Windows (and the equivalent Spotify `PersistentCache` / `Users` folders
  under the home directory on macOS/Linux); the newest account is used.
  The exact paths are in `src/spotify_folders.py`.
* The **Link a playlist** picker shows **📌 Pinned** first (pinned folders
  and playlists), then the folder tree (folders expand on click, nested
  folders included, `/` and `+` in names decoded), then playlists that are
  not in a folder.
* If the desktop app is not installed (or never opened), the picker falls
  back to the flat playlist list from the Web API.
* `GET /api/spotify/folders` returns the parsed tree + pinned uris; the ⟳
  button in the dialog re-reads it.

### Traktor folders in the link picker

The Traktor playlist picker on the right side of the dialog uses the same
folder tree: the `collection.nml` playlist tree (the `folder / subfolder`
path parts become collapsible folders with playlist counts, the top-level
playlists are listed too; the filter box searches all playlists).  The tree
is included in `GET /api/state` as `traktor_tree`.

## Ignoring missing tracks

In **View tracks → Missing**, each missing Spotify track has an **Ignore**
button.  Ignored tracks move to the “Ignored missing” section (with
**Un-ignore**) and are not counted as missing; they are also left out of the
coverage denominator.  Stored per link in `config.json` as
`"ignored_missing": ["<spotify track id>", ...]`.

## Running a command for a missing track

Each missing track has a **▶ Run** button (on the detail Missing tab and, on
hover, on the card's missing list).  It runs the **active command template**
from **Settings → Missing-track command templates**.

### Checkboxes: run several tracks, one at a time

Every missing track has a checkbox (on the cards' missing lists and in the
detail Missing tab), plus **Check all** / **Uncheck all** in the card header
and **Run checked (n)** above the list.  ▶ Run checked queues one command per
checked track:

* **only one command runs at a time** — the server starts the first job and
  keeps the rest as `queued` (a job's `status` is `queued`, `running`,
  `done` or `failed`);
* as soon as the running command finishes, the next queued job starts
  automatically (oldest first), even if it failed;
* queued rows show a `queued` badge, the running one `running…`; the
  Command output panel shows the queue length and the job selector lists
  queued jobs with a `…` mark;
* the selection is per playlist and is cleared for tracks that are no longer
  missing.

### Adding the downloaded file to the Traktor playlist

When a finished job has produced an audio file for the track, the Command
output panel shows an **＋ Add to Traktor: <folder> / <playlist> (n)** button.
The file is found in this order:

1. the file the command itself reported as its result in its output
   (`succeeded:` / `downloading:` lines naming a file that now exists — this
   also catches a re-download that overwrote a file that was already there);
2. a new audio file in the playlist's folder (not there before the command
   ran) whose name matches the track's title — the artist is not required,
   downloaders often name files `01 - Title.flac`;
3. the output said **already exists** (sockseek skips tracks it finds in the
   folder, whatever format): the existing file named after the track's
   title in the playlist's folder is offered — **unless the template asks
   for lossless** (`--format aiff,flac` and the like) and the file is an
   mp3/m4a/ogg/opus/wma: an mp3 is what you want to replace, so it does not
   count as the track being there.  A lossless file that is there (e.g. an
   aiff) is offered.

Pressing the button:

1. refuses while Traktor is running (Traktor rewrites `collection.nml` on
   exit and would lose the change);
2. writes one backup beside `collection.nml` (`collection.nml.bak-<time>`);
3. adds a `<COLLECTION>` `<ENTRY>` for the new file (with `VOLUME`/`DIR`/
   `FILE` in Traktor's format and the artist/title guessed from the file
   name) and appends the `<PRIMARYKEY>` to the linked playlist's
   `<PLAYLIST>` (its `ENTRIES` count is bumped).  A file already in the
   collection is only added to the playlist; one already in the playlist is
   skipped, so importing twice never duplicates;
4. re-reads the collection, so the playlist's track count and comparison
   update right away.

The edit is surgical text surgery on the XML (all other lines of the file
stay byte-for-byte identical) and the result is validated as XML before it
is written.  The plan is remembered with the job, so the button is still
there after a page reload or server restart.  It can be inspected without
writing with
`POST /api/traktor/import {"job_id": …}`; add `"apply": true` to write
(a `"files"` list overrides the detected files).

### Command templates

A template is a named command, e.g. `SpotiFLAC` → `SpotiFLAC.exe {link}`.
Settings → *Missing-track command templates*:

* pick a saved template in the select, the name + command fields fill in;
  **Use** makes it the active one (what ▶ Run executes);
* edit the name/command and **Save template** to add a new template or
  update one with the same name (it becomes active);
* **Delete** removes the selected template (if it was active, the first
  remaining template becomes active).

The **Run with** select in the Command output panel header switches the
active template on the fly.  Templates are stored in `config.json` as
`"commands": [{"name": ..., "command": ...}]`; `"command"` holds the active
template's text (`GET /api/state` returns `commands` and `active_command`).

### Placeholders

| Placeholder | Value |
|---|---|
| `{link}` | the Spotify track URL: `https://open.spotify.com/track/<id>` |
| `{spotify_id}` | the Spotify track id |
| `{title}` | the track's title |
| `{artist}` | the **first** artist only (e.g. `Artist A` for "Artist A, Artist B") |
| `{artists}` | all artists, comma-joined (`Artist A, Artist B`) |

Example: `"X:/Tools/something.exe" --extract-artist "{artist} - {title}" -o .`
(quote paths/values that contain spaces).

The command is started in the **folder where the playlist's own files
live** — the most common directory of the playlist's matched Traktor files
(the files on disk win).  So a downloader that writes to its working
directory lands next to the other files of that playlist.  A link may
override the template with its own `"command"`.

### Command output

The command's **stdout and stderr are captured** (no console window pops up)
and shown in a **Command output panel** at the bottom of the page. It opens
automatically when you press ▶ Run and updates live while the command runs:

* header: status dot (blue = running, green = done, red = failed), a picker
  for the recent commands (one entry per run: `✓/✗/⏳ track — artist`), the
  exit status and a **Hide** button;
* meta: the track, the expanded command line, the folder it runs in, start
  time, pid and duration;
* body: the captured output (monospace, scrollable; the last 4000 lines are
  kept).

The **Output** button in the top bar (shown once a command has run, with a
badge for running jobs) reopens the panel and switches between the recent
jobs.  The last 30 jobs are kept in memory by the server; the output is
polled from `GET /api/job?id=…` while the command is running.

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

**Auto-merge.** A Traktor extra is merged with a still-missing Spotify track
automatically when the normalised titles are equal **and** the durations
agree (Traktor `PLAYTIME` vs. the Spotify track length, within 5 seconds).
This catches extras whose Traktor metadata is wrong — the artist is often a
label name or an old tag (e.g. `Bristol Style` / "Born On Road") — while a
different length means a different song and is not merged (e.g. `TEST ME`
172 s vs `Test Me` 223 s).  Auto-merged pairs show as `merged ✨` in the
Matched tab; a manual merge always wins over the automatic one.

## Buttons

| Button | What it does |
|---|---|
| **Refresh** | Re-reads `collection.nml` and re-renders the overview (uses cached Spotify data). |
| **Refresh Spotify** | Re-fetches every linked Spotify playlist from the API (overwrites cached snapshots). |
| *card* → Refresh Spotify | Same, for one playlist only. |
| *card* → View tracks | Missing (thumbnail list) / Matched / Extra tables for the playlist. |
| *card* → Edit link | Change the Traktor playlist or display name of a link. |
| *card* → Unlink | Remove the link from `config.json`. |
| *card* → ↑ / ↓ | Shown in **Own order** mode: move the playlist. |
| *card* → missing header | Collapse / expand the missing-tracks list (drag its bottom edge to resize every list). |
| *card* → ▶ (on a missing track) | Run the configured command for that track, in the playlist's file folder; output shows in the Command output panel. |
| *card* → checkbox / **Check all** / **Run checked (n)** | Select missing tracks and run the active command for all of them, one at a time (the rest wait in the queue). |
| Command output → **＋ Add to Traktor: …** | Add the file a finished command downloaded to the playlist's Traktor playlist in `collection.nml` (backup first; Traktor must be closed). |
| **Output** (top bar) | Show the Command output panel again (live output of the ▶ Run commands). |
| *toolbar* → List height | Height in px of every missing list on the cards. |

Spotify API responses are cached per playlist in `cache/spotify/<id>.json`, so
the overview works without hitting the API (and offline) until you click
Refresh Spotify.  The cache also stores each track's album image URL for the
thumbnail lists.

## Files

```
src/server.py           HTTP server + JSON API + OAuth callback
src/app.py              config, comparison logic (links, matching, overview)
src/spotify.py          Spotify Web API client (PKCE auth, token refresh, paging, cache)
src/spotify_folders.py  reads Spotify folders + pinned items from the desktop app's LevelDB
src/match.py            fuzzy track matcher
src/parse.py            Traktor NML / playlist file parsers
static/                 web UI (no build step)
config.json             port, collection path, client id, linked playlists (ignored by git)
cache/spotify/          tokens and per-playlist snapshots (ignored by git)
```

### API reference (if you want to script it)

```
GET  /api/overview                 comparison for all links + summary + sort/order + missing_height
GET  /api/state                    collection + Spotify connection + playlist lists + traktor_tree
POST /api/config                   {traktor_nml?, spotify_client_id?, playlists?, port?,
                                    command?, missing_height?}
POST /api/links                    {link: {name, spotify:{id}, traktor}}  /  {link, replace_index}
POST /api/links/delete             {key: <spotify id>}
POST /api/order                    {order: [<spotify id>, ...]}       own order
POST /api/sort                     {key, dir}                         sort option
POST /api/missing_height           {height}  shared height (px) of all missing lists
POST /api/commands/save            {name, command, old_name?}  save a template (and make it active)
POST /api/commands/activate        {name}  make a template the active one
POST /api/commands/delete          {name}  delete a template (falls back to the first remaining)
POST /api/run                      {playlist_id, spotify_id}  run the active template for a missing track
                                    → {ok, job_id, pid, command, cwd, link, job}; only one command runs
                                    at a time — further runs wait with status "queued"
GET  /api/jobs                     recent command jobs (newest first, incl. output); same as /api/queue
GET  /api/job?id=…                 one job: {status: queued|running|done|failed, returncode, output[], cwd, ...}
POST /api/traktor/import           {job_id}                        plan: find the downloaded file(s) and what
                                    {job_id, apply: true, files?}    adding them to the Traktor playlist would do
POST /api/extras/ignore            {playlist_id, traktor_key, ignore: true|false}
POST /api/extras/ignore_missing    {playlist_id, spotify_id, ignore: true|false}
POST /api/extras/merge             {playlist_id, traktor_key, spotify_id|null}
POST /api/spotify/auth/start       {authorize_url, redirect_uri}
GET  /api/spotify/playlists        your library playlists (API)
GET  /api/spotify/playlist?id=…    cached playlist (+ ?refresh=1 to fetch)
GET  /api/spotify/folders          real Spotify folders + pinned items (+ ?refresh=1)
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
