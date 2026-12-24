# playlist-tidy

Merge all your Spotify playlists and Liked Songs into **one playlist**, without **duplicates** and without
**unavailable (greyed-out) tracks**. When a greyed-out track has another playable version on Spotify,
it is swapped in instead of dropped.

- **Smart duplicates**: catches the same track, *and* the same recording released on another
  album / single / compilation (via ISRC). Optional fuzzy mode for remasters.
- **Safe by default**: every run is a dry run with a CSV report until you add `--apply`.
  Before removing anything it backs up the playlist, and `--restore` undoes it.
- **Incremental**: re-run it any time. It edits the playlist in place: it removes only what has to
  go and appends what's new, so every other track keeps its "date added" (sort by date to see
  what's new). Unchanged playlists are cached locally, so repeated runs cost few API requests.
- **History**: every track added to or removed from a playlist is logged with the date in
  `reports/<playlist>_history.csv`.
- **Remembers greyed-out tracks**: Spotify's API sometimes reports a track as playable while the
  app still greys it out. Once a track has been seen greyed out it stays out until you run with
  `--recheck-unavailable`.
- **Verifiable**: `--check` tells you, for every track in your playlists, whether it made it in
  (or why not).
- **Zero dependencies**: a single Python file, standard library only.

> Not affiliated with or endorsed by Spotify.

## Requirements

- Python 3.9+
- A **Spotify Premium** account (Spotify requires it for personal developer apps since 2026)
- Your own Spotify app (free, ~5 minutes, see below). Each user needs their own: personal apps
  are limited to 5 users and a low daily request quota.

## Setup

1. Go to <https://developer.spotify.com/dashboard> and click **Create app**.
2. Set **Redirect URI** to `http://127.0.0.1:8888/callback`, tick **Web API**, and save.
3. Copy the **Client ID** from *Settings* (no client secret is needed — the login uses PKCE).
4. Install and log in once:

```bash
pipx install .        # or just run: python playlist_tidy.py ...
playlist-tidy --merge --client-id YOUR_CLIENT_ID
```

A browser window opens to authorize the app. The Client ID and login are remembered.

## Usage

```bash
# Merge everything into "All" (dry run: nothing changes, writes a report)
playlist-tidy --merge
# ...for real. If "All" exists, only new tracks are added and it gets cleaned.
playlist-tidy --merge --apply

# Verify that every track from your playlists is in "All"
playlist-tidy --check

# Clean a single playlist -> creates "<name> (tidy)"
playlist-tidy "Road trip" --apply
# ...or clean it in place (a backup is saved first)
playlist-tidy "Road trip" --apply --overwrite
# Undo a change
playlist-tidy --restore path/to/backup.json
```

Instead of a name you can pass a playlist **link** or ID. Use `liked` for Liked Songs
(a new playlist is created; your likes are never modified).

## Options

| Option | What it does |
|---|---|
| `--duplicates exact` | Only removes the exact same track. |
| `--duplicates recording` | **(default)** Also the same recording on another album/single/compilation (ISRC). |
| `--duplicates similar` | Also same title + artist with length ±2 s (e.g. "Remastered"). Check the report. |
| `--no-replace` | Remove greyed-out tracks without searching for another version. |
| `--dest NAME` | Destination playlist for `--merge` / `--check` (default `All`). |
| `--exclude A B` | Your playlists to leave out of the merge. |
| `--no-liked` | Don't include Liked Songs. |
| `--name NAME` | Name of the new playlist when cleaning a single one. |
| `--no-cache` | Read everything from Spotify again (otherwise each playlist is re-read when it changes or after 7 days). |
| `--recheck-unavailable` | Forget which tracks were greyed out in earlier runs and trust what Spotify says now. |
| `--port N` | Local port for the login redirect (must match your app's Redirect URI). |

## Where your data lives

Credentials, cache, reports and backups are stored **outside the code folder**:

- Windows: `%APPDATA%\playlist-tidy\`
- macOS / Linux: `~/.config/playlist-tidy/`

Override with the `PLAYLIST_TIDY_HOME` environment variable. Nothing is sent anywhere except to Spotify.

## Limitations

- **Other people's playlists** can't be read through the API (Spotify restriction since 2026).
  Add them to your destination playlist by hand in the app ("Add to other playlist") and re-run:
  whatever is already in the destination is kept and cleaned.
- **Local files** can't be added through the API, so they are not copied.
- A playlist holds about **10,000 tracks**; larger results are split into "(1)", "(2)", …
- **Rate limits**: personal apps have a low daily quota. If it's exceeded Spotify blocks the app
  for hours; the tool stops and tells you how long. The cache keeps later runs cheap.
- `--restore` rewrites the whole playlist, which resets the "date added" of its tracks.
- Empty slots left by tracks Spotify deleted can't be removed through the API; remove them in the app.
- Playlists created by the tool carry `[playlist-tidy]` in their description and are never merged again.

## License

[MIT](LICENSE)

## Development

```bash
python tests/test_offline.py     # offline tests with a fake Spotify API (no account needed)
```
