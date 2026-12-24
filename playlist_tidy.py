#!/usr/bin/env python3
"""
playlist-tidy: merge and clean up your Spotify playlists.

  - removes duplicates (same track, same recording on another album/single and,
    optionally, near-identical versions),
  - removes unavailable tracks (the greyed-out ones). If another playable version
    of the same song exists, it is swapped in instead.

Modes:
  <playlist>         clean one playlist (or "liked") -> "<name> (tidy)"
  --merge            all your playlists + Liked Songs -> one playlist (default "All")
  --check            verify that every track from your playlists is in the destination
  --restore BACKUP   undo a change (a backup is saved before anything is removed)

Dry run by default: nothing is changed and a CSV report is written. Use --apply to make changes.

Everything already read is cached per playlist version (snapshot_id): unchanged playlists are
not requested again (Spotify personal-tier apps have a low daily request quota).

Standard library only. Targets the Spotify Web API after the February/March 2026 changes
(/playlists/{id}/items, POST /me/playlists, "item" field, search limit 10).
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import http.server
import json
import os
import re
import secrets
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import Counter
from dataclasses import asdict, dataclass, field
from dataclasses import replace as replace_dc
from datetime import datetime
from pathlib import Path

__version__ = "1.0.0"
APP_NAME = "playlist-tidy"


def data_dir() -> Path:
    """Where credentials, cache, reports and backups live (never inside the code folder)."""
    if os.environ.get("PLAYLIST_TIDY_HOME"):
        return Path(os.environ["PLAYLIST_TIDY_HOME"])
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or Path.home()) / APP_NAME
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / APP_NAME


DATA = data_dir()
CONFIG_FILE = DATA / "config.json"
TOKEN_FILE = DATA / "token.json"
REPORTS_DIR = DATA / "reports"
BACKUPS_DIR = DATA / "backups"
CACHE_DIR = DATA / "cache"

API = "https://api.spotify.com/v1"
AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
REDIRECT_HOST = "127.0.0.1"
SCOPES = (
    "playlist-read-private playlist-read-collaborative "
    "playlist-modify-private playlist-modify-public "
    "user-library-read user-read-private"
)
MARKET = "from_token"  # the account's country (GET /me no longer returns it)
ITEMS_PARAMS = {"limit": 100, "market": MARKET, "additional_types": "track,episode"}
PLAYLIST_MAX = 10_000  # Spotify's approximate per-playlist limit
MARKER = f"[{APP_NAME}]"  # added to the description of playlists this tool creates
LIKED_ALIASES = {"liked", "liked songs", "liked-songs", "saved"}


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o600)


# --------------------------------------------------------------------------- #
#  Authentication (Authorization Code + PKCE: no client secret needed)
# --------------------------------------------------------------------------- #
class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    result: dict = {}

    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/callback":
            self.send_response(404)
            self.end_headers()
            return
        _CallbackHandler.result = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"<h2>Done. You can close this tab and go back to the terminal.</h2>")

    def log_message(self, *args):
        pass


def _post_form(url: str, data: dict) -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Authentication error ({e.code}): {e.read().decode('utf-8', 'replace')}") from None


class Auth:
    def __init__(self, client_id: str, port: int):
        self.client_id = client_id
        self.redirect_uri = f"http://{REDIRECT_HOST}:{port}/callback"
        self.port = port
        self.token: dict | None = None
        if TOKEN_FILE.exists():
            tok = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
            granted = set(tok.get("scope", "").split())
            if tok.get("client_id") == client_id and set(SCOPES.split()) <= granted:
                self.token = tok

    def _store(self, data: dict) -> None:
        if "refresh_token" not in data and self.token:
            data["refresh_token"] = self.token.get("refresh_token")
        data["expires_at"] = time.time() + data.get("expires_in", 3600) - 60
        data["client_id"] = self.client_id
        self.token = data
        write_private(TOKEN_FILE, json.dumps(data))

    def access_token(self) -> str:
        if not self.token:
            self._login()
        elif time.time() >= self.token.get("expires_at", 0):
            try:
                self._refresh()
            except RuntimeError:
                self._login()
        return self.token["access_token"]

    def invalidate(self) -> None:
        if self.token:
            self.token["expires_at"] = 0

    def _refresh(self) -> None:
        self._store(_post_form(TOKEN_URL, {
            "grant_type": "refresh_token",
            "refresh_token": self.token["refresh_token"],
            "client_id": self.client_id,
        }))

    def _login(self) -> None:
        verifier = secrets.token_urlsafe(64)[:128]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(16)
        url = AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
            "scope": SCOPES,
            "state": state,
        })
        _CallbackHandler.result = {}
        server = http.server.HTTPServer((REDIRECT_HOST, self.port), _CallbackHandler)
        server.timeout = 1
        print("\nYour browser will open so you can authorize access to your Spotify account.")
        print(f"If it doesn't open, paste this address into your browser:\n{url}\n")
        webbrowser.open(url)
        deadline = time.time() + 300
        try:
            while not _CallbackHandler.result and time.time() < deadline:
                server.handle_request()
        finally:
            server.server_close()
        res = _CallbackHandler.result
        if not res:
            raise RuntimeError("No authorization received within 5 minutes.")
        if res.get("state") != state:
            raise RuntimeError("Spotify's response does not match (state). Please try again.")
        if "error" in res:
            raise RuntimeError(f"Spotify denied the authorization: {res['error']}")
        self._store(_post_form(TOKEN_URL, {
            "grant_type": "authorization_code",
            "code": res["code"],
            "redirect_uri": self.redirect_uri,
            "client_id": self.client_id,
            "code_verifier": verifier,
        }))
        print("Authorized.\n")


# --------------------------------------------------------------------------- #
#  API client
# --------------------------------------------------------------------------- #
class SpotifyError(RuntimeError):
    def __init__(self, status: int, body: str, method: str, url: str):
        super().__init__(f"{method} {url} -> {status}: {body}")
        self.status, self.body = status, body


class Spotify:
    def __init__(self, auth: Auth):
        self.auth = auth

    def request(self, method: str, path: str, params: dict | None = None, body=None):
        url = path if path.startswith("http") else API + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(7):
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header("Authorization", "Bearer " + self.auth.access_token())
            if data is not None:
                req.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    wait = int(e.headers.get("Retry-After") or 2) + 1
                    if wait > 120:
                        raise SpotifyError(429, f"Spotify has rate-limited your app for {wait // 60} min. "
                                                "Run it again after that.", method, url) from None
                    print(f"  (Spotify asks to wait {wait} s…)")
                    time.sleep(wait)
                    continue
                if e.code == 401 and attempt == 0:
                    self.auth.invalidate()
                    continue
                if e.code >= 500:
                    time.sleep(2 ** attempt)
                    continue
                raise SpotifyError(e.code, e.read().decode("utf-8", "replace"), method, url) from None
            except (urllib.error.URLError, TimeoutError):
                time.sleep(2 ** attempt)
        raise SpotifyError(0, "too many retries", method, url)

    def paginate(self, path: str, params: dict):
        url, p = path, params
        while url:
            page = self.request("GET", url, p)
            yield from page.get("items", [])
            url, p = page.get("next"), None


# --------------------------------------------------------------------------- #
#  Model and logic (pure functions, testable offline)
# --------------------------------------------------------------------------- #
@dataclass
class Entry:
    pos: int
    uri: str
    type: str
    name: str
    artists: list[str]
    album: str
    duration_ms: int
    isrc: str | None
    playable: bool | None  # True / False / None = Spotify doesn't say
    reason: str = ""
    local: bool = False
    source: str = ""

    @property
    def artist_str(self) -> str:
        return ", ".join(self.artists)


def playability(obj: dict) -> tuple[bool | None, str]:
    if obj.get("is_local"):
        return None, "local file"
    reason = (obj.get("restrictions") or {}).get("reason")
    playable = obj.get("is_playable")
    if playable is False or reason:
        return False, {"market": "not available in your country",
                       "product": "not available for your account type",
                       "explicit": "blocked by the explicit-content filter"}.get(reason or "", "unavailable (greyed out)")
    if playable is True:
        return True, ""
    return None, "Spotify doesn't say whether it is available"


def entry_from(obj: dict, pos: int = 0, is_local: bool = False, source: str = "") -> Entry:
    typ = obj.get("type") or "track"
    if typ == "episode":
        show = (obj.get("show") or {}).get("name", "")
        artists, album = [show], show
    else:
        artists = [a.get("name", "") for a in obj.get("artists") or []]
        album = (obj.get("album") or {}).get("name", "")
    playable, reason = playability(obj)
    isrc = (obj.get("external_ids") or {}).get("isrc")
    return Entry(
        pos=pos, uri=obj.get("uri") or "", type=typ, name=obj.get("name") or "",
        artists=artists, album=album, duration_ms=obj.get("duration_ms") or 0,
        isrc=isrc.upper() if isrc else None, playable=playable, reason=reason,
        local=bool(is_local or obj.get("is_local")), source=source,
    )


def parse_rows(rows, start: int = 0, source: str = "") -> tuple[list[Entry], int]:
    """Turn API rows into Entry objects. Returns (entries, number of empty slots)."""
    entries, gone = [], 0
    for pos, row in enumerate(rows, start):
        obj = row.get("item")
        if not isinstance(obj, dict):  # since Feb 2026 'track' may be a boolean
            obj = row.get("track")
        if not isinstance(obj, dict) or not obj.get("uri"):
            gone += 1  # track removed from Spotify altogether
            continue
        entries.append(entry_from(obj, pos, bool(row.get("is_local")), source))
    return entries, gone


_FEAT = re.compile(r"[\(\[]\s*(feat|ft|with|con)\b[^\)\]]*[\)\]]", re.I)
_REMASTER_PAREN = re.compile(r"[\(\[][^\)\]]*remaster[^\)\]]*[\)\]]", re.I)
_REMASTER_DASH = re.compile(r"\s[-–]\s[^-–]*remaster.*$", re.I)


def norm_text(s: str) -> str:
    raw = s or ""
    s = _FEAT.sub(" ", raw)
    s = _REMASTER_PAREN.sub(" ", s)
    s = _REMASTER_DASH.sub(" ", s)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    s = re.sub(r"[\W_]+", " ", s).strip()
    return s or raw.casefold().strip()


def _similar_key(e: Entry) -> tuple[str, str] | None:
    return (norm_text(e.name), norm_text(e.artists[0])) if e.type == "track" and e.artists else None


def find_duplicates(entries: list[Entry], level: str) -> tuple[list[Entry], list[tuple[Entry, Entry, str]]]:
    """level: 'exact' | 'recording' | 'similar'. Keeps the first occurrence."""
    keep: list[Entry] = []
    dups: list[tuple[Entry, Entry, str]] = []
    by_uri: dict[str, Entry] = {}
    by_isrc: dict[str, Entry] = {}
    by_sim: dict[tuple[str, str], list[Entry]] = {}
    for e in entries:
        key = _similar_key(e) if level == "similar" else None
        match, why = None, ""
        if e.uri in by_uri:
            match, why = by_uri[e.uri], "duplicate (same track)"
        elif level != "exact" and e.isrc in by_isrc:
            match, why = by_isrc[e.isrc], "duplicate (same recording on another album/single)"
        elif key:
            match = next((o for o in by_sim.get(key, []) if abs(o.duration_ms - e.duration_ms) <= 2000), None)
            why = "duplicate (same title, artist and length)"
        if match:
            dups.append((e, match, why))
            continue
        keep.append(e)
        by_uri[e.uri] = e
        if e.isrc:
            by_isrc[e.isrc] = e
        if key:
            by_sim.setdefault(key, []).append(e)
    return keep, dups


@dataclass
class Analysis:
    final: list[Entry]
    report: list[dict]
    total: int
    gone: int
    replaced: int = 0
    removed_unavailable: int = 0
    duplicates: Counter = field(default_factory=Counter)
    local_files: int = 0
    unknown: int = 0


REPORT_COLS = ["action", "reason", "source", "position", "track", "artists", "album", "uri", "related_to"]


def _report_row(action: str, reason: str, e: Entry, other: Entry | None = None) -> dict:
    return {
        "action": action, "reason": reason, "source": e.source, "position": e.pos + 1,
        "track": e.name, "artists": e.artist_str, "album": e.album, "uri": e.uri,
        "related_to": f"{other.name} — {other.artist_str} [{other.album}] {other.uri}" if other else "",
    }


def analyze(entries: list[Entry], gone: int, finder, level: str) -> Analysis:
    """finder: callable Entry -> Entry|None that looks for a playable version and has a `disabled`
    attribute (ReplacementFinder), or None to skip searching."""
    a = Analysis(final=[], report=[], total=len(entries) + gone, gone=gone)
    # ISRCs already playable in another entry: no need to search for those greyed-out tracks.
    available_isrcs = {e.isrc for e in entries if e.isrc and e.playable is not False and not e.local}
    candidates: list[Entry] = []
    for e in entries:
        if e.local:
            a.local_files += 1
            a.report.append(_report_row("not copied", "local file (the API cannot add them)", e))
            continue
        if e.playable is False:
            if e.isrc in available_isrcs:
                why, alt = "a playable version is already in your playlists", None
            else:
                alt = finder(e) if finder and e.type == "track" else None
                why = ("no alternative searched (Spotify blocked searches)"
                       if finder and finder.disabled else "no alternative version")
            if alt:
                alt = replace_dc(alt, pos=e.pos, source=e.source)
                a.replaced += 1
                a.report.append(_report_row("replaced", f"{e.reason}; swapped for a playable version", e, alt))
                candidates.append(alt)
            else:
                a.removed_unavailable += 1
                a.report.append(_report_row("removed", f"{e.reason}; {why}", e))
            continue
        if e.playable is None:
            a.unknown += 1
        candidates.append(e)

    a.final, dups = find_duplicates(candidates, level)
    for e, match, why in dups:
        a.duplicates[why] += 1
        a.report.append(_report_row("removed", why, e, match))
    a.report.sort(key=lambda r: r["position"])
    return a


# --------------------------------------------------------------------------- #
#  On-disk caches (to spend as few requests as possible)
# --------------------------------------------------------------------------- #
class JsonCache:
    def __init__(self, name: str, enabled: bool = True):
        self.path = CACHE_DIR / name
        self.enabled = enabled  # False: stored data isn't used for reads, but is still updated
        self.data: dict = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}

    def save(self) -> None:
        write_private(self.path, json.dumps(self.data, ensure_ascii=False))


# Availability can change without the playlist changing: re-read each playlist at least this often.
CACHE_MAX_AGE = 7 * 24 * 3600


class PlaylistCache(JsonCache):
    """Entries of each playlist, stored by snapshot_id (the playlist's «version»)."""

    def __init__(self, enabled: bool = True):
        super().__init__("playlists.json", enabled)

    def get(self, pid: str, snapshot: str | None):
        c = self.data.get(pid)
        fresh = c and time.time() - c.get("read_at", 0) < CACHE_MAX_AGE
        if self.enabled and snapshot and fresh and c["snapshot"] == snapshot:
            return [Entry(**d) for d in c["entries"]], c["gone"], c["rows"]
        return None

    def put(self, pid: str, snapshot: str | None, entries: list[Entry], gone: int, rows: int) -> None:
        if snapshot:
            self.data[pid] = {"snapshot": snapshot, "entries": [asdict(e) for e in entries],
                              "gone": gone, "rows": rows, "read_at": time.time()}


class UnavailableMemory(JsonCache):
    """Tracks seen greyed out at least once. Spotify's API sometimes reports a track as playable again
    while the app still greys it out, so once seen greyed out a track stays out until --recheck-unavailable."""

    REASON = "greyed out in an earlier run (use --recheck-unavailable to trust Spotify again)"

    def __init__(self, recheck: bool = False):
        super().__init__("unavailable.json")
        self.recheck = recheck

    def apply(self, entries: list[Entry]) -> list[Entry]:
        greyed_now = {e.uri for e in entries if e.playable is False and not e.local}
        for e in entries:
            if e.uri in greyed_now:
                self.data.setdefault(e.uri, {"since": f"{datetime.now():%Y-%m-%d}", "track": f"{e.name} — {e.artist_str}"})
        out = []
        for e in entries:
            if e.local or e.playable is False:
                pass
            elif e.uri in greyed_now and not self.recheck:
                e = replace_dc(e, playable=False, reason="greyed out in another of your playlists")
            elif e.uri in self.data:
                if self.recheck:
                    del self.data[e.uri]
                else:
                    e = replace_dc(e, playable=False, reason=self.REASON)
            out.append(e)
        return out


# --------------------------------------------------------------------------- #
#  Searching for playable versions
# --------------------------------------------------------------------------- #
class ReplacementFinder(JsonCache):
    """Looks for a playable version of a greyed-out track. Remembers results between runs."""

    def __init__(self, api: Spotify):
        super().__init__("searches.json")
        self.api = api
        self.disabled = False  # True once Spotify blocks searches (long 429)
        self.searches = 0

    def _candidates(self, q: str) -> list[Entry]:
        time.sleep(0.4)  # space searches out so Spotify's burst limit doesn't kick in
        self.searches += 1
        if self.searches % 50 == 0:
            print(f"  … {self.searches} searches done")
        res = self.api.request("GET", "/search", {"q": q[:250], "type": "track", "limit": 10, "market": MARKET})
        return [entry_from(t) for t in (res.get("tracks") or {}).get("items") or []
                if isinstance(t, dict) and t.get("uri")]

    def __call__(self, e: Entry) -> Entry | None:
        key = e.isrc or e.uri
        if key in self.data:
            return Entry(**self.data[key]) if self.data[key] else None
        if self.disabled:
            return None

        def usable(c: Entry) -> bool:
            return c.uri != e.uri and c.playable is not False

        wanted = _similar_key(e)
        try:
            found = None
            if e.isrc:
                found = next((c for c in self._candidates(f"isrc:{e.isrc}") if usable(c)), None)
            if not found and e.artists:
                found = next((c for c in self._candidates(f"track:{e.name} artist:{e.artists[0]}")
                              if usable(c) and _similar_key(c) == wanted
                              and abs(c.duration_ms - e.duration_ms) <= 3000), None)
        except SpotifyError as err:
            if err.status == 429:
                self.disabled = True
                print(f"  Warning: {err.body}\n  No more alternatives will be searched;"
                      " remaining greyed-out tracks are removed without looking for another version.")
            else:
                print(f"  Warning: could not search an alternative for «{e.name}»: {err.status}")
            return None  # errors aren't cached: they'll be retried next time
        self.data[key] = asdict(found) if found else None
        return found


# --------------------------------------------------------------------------- #
#  Reading playlists
# --------------------------------------------------------------------------- #
@dataclass
class Source:
    name: str
    pid: str | None  # None = Liked Songs
    snapshot: str | None = None


class NotReadable(Exception):
    pass


def owner_id(p: dict) -> str | None:
    return (p.get("owner") or {}).get("id")


def parse_playlist_id(text: str) -> str | None:
    m = re.search(r"playlist[/:]([A-Za-z0-9]{22})", text)
    if m:
        return m.group(1)
    return text if re.fullmatch(r"[A-Za-z0-9]{22}", text) else None


def list_playlists(api: Spotify) -> list[dict]:
    return [p for p in api.paginate("/me/playlists", {"limit": 50}) if isinstance(p, dict)]


def find_playlist(playlists: list[dict], name: str, owner: str | None = None, required: bool = True) -> dict | None:
    target = name.casefold().strip()
    exact = [p for p in playlists if (p.get("name") or "").casefold().strip() == target
             and (owner is None or owner_id(p) == owner)]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        lines = "\n".join(f"  {p['id']}  {p['name']}  ({(p.get('owner') or {}).get('display_name', '')})" for p in exact)
        sys.exit(f"There are several playlists called «{name}». Use the ID or link instead of the name:\n{lines}")
    if not required:
        return None
    similar = [p["name"] for p in playlists if target in (p.get("name") or "").casefold()]
    hint = ("\nDid you mean:\n" + "\n".join(f"  {n}" for n in similar[:10])) if similar else ""
    sys.exit(f"Couldn't find a playlist of yours called «{name}».{hint}")


def resolve_playlist(api: Spotify, text: str, playlists: list[dict]) -> dict:
    pid = parse_playlist_id(text)
    if not pid:
        return find_playlist(playlists, text)
    known = next((p for p in playlists if p["id"] == pid), None)
    return known or api.request("GET", f"/playlists/{pid}",
                                {"fields": "id,name,description,collaborative,snapshot_id,owner(id),external_urls"})


def read_source(api: Spotify, cache: PlaylistCache, src: Source) -> tuple[list[Entry], int, int, bool]:
    """Returns (entries, empty slots, row count, whether it came from the cache). Positions are per source."""
    hit = cache.get(src.pid, src.snapshot) if src.pid else None
    if hit:
        return (*hit, True)
    path, params = ((f"/playlists/{src.pid}/items", ITEMS_PARAMS) if src.pid
                    else ("/me/tracks", {"limit": 50, "market": MARKET}))
    try:
        rows = list(api.paginate(path, params))
    except SpotifyError as err:
        if err.status in (403, 404):
            raise NotReadable(src.name) from None
        raise
    entries, gone = parse_rows(rows)
    if src.pid:
        cache.put(src.pid, src.snapshot, entries, gone, len(rows))
    return entries, gone, len(rows), False


def collect(api: Spotify, cache: PlaylistCache, sources: list[Source]):
    """Read every source. Returns (entries, empty slots, {pid: (entries, empty slots)})."""
    entries: list[Entry] = []
    gone_total, pos, parts = 0, 0, {}
    for i, src in enumerate(sources, 1):
        try:
            got, gone, n, cached = read_source(api, cache, src)
        except NotReadable:
            print(f"  [{i}/{len(sources)}] {src.name}: Spotify won't let us read it (not yours), skipped")
            continue
        got = [replace_dc(e, pos=e.pos + pos, source=src.name) for e in got]
        parts[src.pid] = (got, gone)
        entries += got
        gone_total += gone
        pos += n
        print(f"  [{i}/{len(sources)}] {src.name}: {n}{'  (unchanged)' if cached else ''}")
    return entries, gone_total, parts


def merge_sources(playlists: list[dict], me_id: str, dest: dict | None, args) -> tuple[list[Source], list[dict]]:
    """Sources for --merge: the destination (to keep what it already has), Liked Songs and your playlists."""
    excluded = {x.casefold().strip() for x in (args.exclude or [])}
    sources = [Source(dest["name"], dest["id"], dest.get("snapshot_id"))] if dest else []
    if not args.no_liked:
        sources.append(Source("Liked Songs", None))
    foreign = []
    for p in playlists:
        name = (p.get("name") or "").strip()
        if ((dest and p["id"] == dest["id"]) or name.casefold() in excluded
                or MARKER in (p.get("description") or "")):
            continue
        if owner_id(p) == me_id or p.get("collaborative"):
            sources.append(Source(name or p["id"], p["id"], p.get("snapshot_id")))
        else:
            foreign.append(p)
    return sources, foreign


# --------------------------------------------------------------------------- #
#  Writing
# --------------------------------------------------------------------------- #
def add_all(api: Spotify, pid: str, uris: list[str], label: str, done: int = 0) -> str | None:
    snapshot = None
    total = done + len(uris)
    for i in range(0, len(uris), 100):
        snapshot = api.request("POST", f"/playlists/{pid}/items", body={"uris": uris[i:i + 100]}).get("snapshot_id")
        print(f"\r  {label}: {done + min(i + 100, len(uris))}/{total}", end="", flush=True)
    if uris:
        print()
    return snapshot


def remove_all(api: Spotify, pid: str, uris: list[str]) -> str | None:
    """Removes every occurrence of each URI. The other tracks keep their «date added»."""
    snapshot = None
    for i in range(0, len(uris), 100):
        body = {"items": [{"uri": u} for u in uris[i:i + 100]]}
        snapshot = api.request("DELETE", f"/playlists/{pid}/items", body=body).get("snapshot_id")
    return snapshot


def overwrite(api: Spotify, pid: str, uris: list[str], label: str) -> str | None:
    """Replaces the whole playlist (only for --restore): every track gets today's «date added»."""
    snapshot = api.request("PUT", f"/playlists/{pid}/items", body={"uris": uris[:100]}).get("snapshot_id")
    return add_all(api, pid, uris[100:], label, done=len(uris[:100])) or snapshot


def write_new(api: Spotify, name: str, uris: list[str], description: str) -> None:
    parts = [uris[i:i + PLAYLIST_MAX] for i in range(0, len(uris), PLAYLIST_MAX)] or [[]]
    for n, part in enumerate(parts, 1):
        pname = name if len(parts) == 1 else f"{name} ({n})"
        pl = api.request("POST", "/me/playlists",
                         body={"name": pname, "public": False, "description": f"{description} {MARKER}"})
        add_all(api, pl["id"], part, pname)
        print(f"  ✔ {pname}: {(pl.get('external_urls') or {}).get('spotify', pl['id'])}")


def safe_filename(s: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", s).strip() or "playlist"


def save_report(name: str, rows: list[dict]) -> Path:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    path = REPORTS_DIR / f"{safe_filename(name)}_{datetime.now():%Y%m%d_%H%M%S}.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig: opens correctly in Excel
        w = csv.DictWriter(f, fieldnames=REPORT_COLS)
        w.writeheader()
        w.writerows(rows)
    return path


HISTORY_COLS = ["date", "action", "track", "artists", "album", "source", "uri"]


def append_history(name: str, rows: list[dict]) -> Path:
    """One CSV per destination with every track ever added to or removed from it, newest last."""
    path = REPORTS_DIR / f"{safe_filename(name)}_history.csv"
    new = not path.exists()
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    with path.open("a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
        w = csv.DictWriter(f, fieldnames=HISTORY_COLS)
        if new:
            w.writeheader()
        w.writerows(rows)
    return path


def save_backup(pid: str, name: str, uris: list[str]) -> Path:
    path = BACKUPS_DIR / f"{safe_filename(name)}_{datetime.now():%Y%m%d_%H%M%S}.json"
    write_private(path, json.dumps({"playlist_id": pid, "name": name, "date": datetime.now().isoformat(),
                                    "uris": uris}, ensure_ascii=False, indent=1))
    return path


def print_summary(title: str, a: Analysis) -> None:
    print(f"\n=== {title}: {a.total} items ===")
    print(f"  Duplicates removed: {sum(a.duplicates.values())}")
    for why, n in a.duplicates.items():
        print(f"      · {why}: {n}")
    print(f"  Unavailable (greyed out): {a.replaced + a.removed_unavailable + a.gone}")
    print(f"      · swapped for a playable version: {a.replaced}")
    print(f"      · removed: {a.removed_unavailable}")
    if a.gone:
        print(f"      · removed from Spotify (no data): {a.gone}")
    if a.local_files:
        print(f"  Local files (cannot be copied via the API): {a.local_files}")
    print(f"  RESULT: {len(a.final)} tracks")
    if a.unknown:
        print(f"\n  Note: for {a.unknown} tracks ({100 * a.unknown / max(1, a.total):.0f}%) Spotify didn't say"
              " whether they are available, so they couldn't be checked.")


# --------------------------------------------------------------------------- #
#  Shared flow: read sources -> analyze -> write to the destination
# --------------------------------------------------------------------------- #
def sync(api: Spotify, cache: PlaylistCache, args, title: str, sources: list[Source],
         dest: dict | None, new_name: str, desc: str) -> None:
    """dest: existing playlist to update (must be one of the sources), or None to create `new_name`."""
    entries, gone, parts = collect(api, cache, sources)
    memory = UnavailableMemory(args.recheck_unavailable)
    entries = memory.apply(entries)
    memory.save()
    finder = None if args.no_replace else ReplacementFinder(api)
    if finder and any(e.playable is False for e in entries):
        print("\nLooking for playable versions of greyed-out tracks…")
    a = analyze(entries, gone, finder, args.duplicates)
    if finder:
        finder.save()

    print_summary(title, a)
    print(f"\nReport with every change:\n  {save_report(title, a.report)}")

    uris = [e.uri for e in a.final]
    # What to compare against to know whether anything changes: the destination, or the only source.
    base = parts.get(dest["id"]) if dest else (parts.get(sources[0].pid) if len(sources) == 1 else None)
    base_entries, base_gone = base or ([], 0)
    current = [e.uri for e in base_entries if not e.local]
    # Edit in place: remove what goes, append what's new. Tracks that stay keep their «date added».
    # A URI that appears more than once is removed (all copies) and added back once at the end.
    counts = Counter(current)
    keep_set = set(uris)
    drop = [u for u in counts if u not in keep_set or counts[u] > 1]
    drop_set = set(drop)
    kept = [u for u in current if u not in drop_set]
    kept_set = set(kept)
    add = [u for u in uris if u not in kept_set]
    if base and not drop and not add:
        print("\nNothing to change. ✔")
        if base_gone:
            print(f"  ({base_gone} empty slots of tracks deleted from Spotify can't be removed through the API.)")
        return
    if dest and len(uris) > PLAYLIST_MAX:
        sys.exit(f"\nThe result has {len(uris)} tracks and a playlist holds about {PLAYLIST_MAX}. "
                 "Leave some playlists out with --exclude or use --no-liked.")
    if not args.apply:
        change = f" (removing {len(drop)}, adding {len(add)})" if dest else ""
        print(f"\nThis was a DRY RUN: nothing was changed. "
              f"«{dest['name'] if dest else new_name}» would end up with {len(uris)} tracks{change}.")
        print("To do it for real, run the same command with --apply")
        return

    if not dest:
        print(f"\nCreating «{new_name}»…")
        write_new(api, new_name, uris, desc)
        return
    snapshot, backup = None, None
    if drop:
        backup = save_backup(dest["id"], dest["name"], current)
        print(f"\nBackup of «{dest['name']}» saved to:\n  {backup}")
        print(f"Removing {len(drop)} tracks from «{dest['name']}»…")
        snapshot = remove_all(api, dest["id"], drop)
    if add:
        print(f"\nAdding {len(add)} new tracks to «{dest['name']}»…")
        snapshot = add_all(api, dest["id"], add, dest["name"]) or snapshot
    if backup:
        print(f"To undo: {APP_NAME} --restore \"{backup}\"")

    now = f"{datetime.now():%Y-%m-%d %H:%M}"
    by_uri = {e.uri: e for e in base_entries + a.final}
    readded = {u for u in drop if u in keep_set}
    history = [{"date": now, "action": "removed", "track": e.name, "artists": e.artist_str, "album": e.album,
                "source": "", "uri": u} for u in drop if u not in readded for e in [by_uri[u]]]
    history += [{"date": now, "action": "added", "track": e.name, "artists": e.artist_str, "album": e.album,
                 "source": e.source, "uri": u} for u in add if u not in readded for e in [by_uri[u]]]
    if history:
        print(f"History of «{dest['name']}» (every track added/removed, with dates):\n"
              f"  {append_history(dest['name'], history)}")

    # What we just wrote is the destination's new version: no need to read it next time.
    final = [replace_dc(by_uri[u], pos=i, source="") for i, u in enumerate(kept + add)]
    local = [e for e in base_entries if e.local]
    cache.put(dest["id"], snapshot, local + final, base_gone, len(local) + len(final) + base_gone)
    print(f"✔ Done: {(dest.get('external_urls') or {}).get('spotify', '')}")


def run_single(api: Spotify, cache: PlaylistCache, args, me_id: str, playlists: list[dict]) -> None:
    if args.playlist.casefold().strip() in LIKED_ALIASES:
        if args.overwrite:
            sys.exit("Liked Songs can't be overwritten. Drop --overwrite to create a new playlist.")
        src, dest = Source("Liked Songs", None), None
    else:
        p = resolve_playlist(api, args.playlist, playlists)
        if owner_id(p) != me_id and not p.get("collaborative"):
            print("Warning: this playlist isn't yours. Since 2026 Spotify doesn't let apps read the tracks of "
                  "other people's playlists; if it fails, copy it into a playlist of your own first.")
        if args.overwrite and owner_id(p) != me_id:
            sys.exit("You can only overwrite playlists you own.")
        src, dest = Source(p.get("name") or p["id"], p["id"], p.get("snapshot_id")), (p if args.overwrite else None)
    print(f"Reading «{src.name}»…")
    sync(api, cache, args, src.name, [src], dest, args.name or f"{src.name} (tidy)",
         f"«{src.name}» without duplicates or unavailable tracks ({datetime.now():%Y-%m-%d}).")


def run_merge(api: Spotify, cache: PlaylistCache, args, me_id: str, playlists: list[dict]) -> None:
    dest = find_playlist(playlists, args.dest, owner=me_id, required=False)
    sources, foreign = merge_sources(playlists, me_id, dest, args)
    print(f"Sources: {len(sources)}\n")
    if foreign:
        print(f"  {len(foreign)} playlists you follow aren't yours and the API can't read them. To include one,"
              f" add it to «{args.dest}» by hand (··· → Add to other playlist) and run again:"
              " whatever is already in the destination is kept.\n")
    sync(api, cache, args, f"merge_{args.dest}", sources, dest, args.dest,
         f"All my playlists and Liked Songs, without duplicates or unavailable tracks. "
         f"Updated {datetime.now():%Y-%m-%d}.")


def run_check(api: Spotify, cache: PlaylistCache, args, me_id: str, playlists: list[dict]) -> None:
    """Check that every track in your playlists and Liked Songs is in the destination (or why not)."""
    dest = find_playlist(playlists, args.dest, owner=me_id)
    sources, _ = merge_sources(playlists, me_id, dest, args)
    memory = UnavailableMemory(args.recheck_unavailable)
    entries = memory.apply(collect(api, cache, sources[1:])[0])  # everything except the destination itself
    print(f"Reading «{dest['name']}» as it is on Spotify right now…")
    dest_entries, dest_gone, _, _ = read_source(api, PlaylistCache(enabled=False), Source(dest["name"], dest["id"]))
    dest_entries = memory.apply(dest_entries)
    memory.save()

    # Destination entries go first: a source track that «duplicates» one of them is already there.
    in_dest = {id(e) for e in dest_entries}
    _, dups = find_duplicates(dest_entries + entries, args.duplicates)
    found = {id(e): why for e, match, why in dups if id(match) in in_dest}
    result, missing = Counter(), []
    for e in entries:
        if id(e) in found:
            result["in the destination" + (" (another release of the same recording)"
                                           if "recording" in found[id(e)] else "")] += 1
        elif e.local:
            result["left out on purpose: local file"] += 1
        elif e.playable is False:
            result["left out on purpose: greyed out"] += 1
        else:
            missing.append(e)
    _, dest_dups = find_duplicates(dest_entries, args.duplicates)
    print(f"\n=== Checking «{dest['name']}» ({len(dest_entries)} tracks) against {len(entries)} tracks"
          f" from {len(sources) - 1} sources ===")
    for k, v in result.most_common():
        print(f"  {v:6d}  {k}")
    print(f"  {len(missing):6d}  MISSING")
    for e in missing[:50]:
        print(f"      · {e.name} — {e.artist_str}  [{e.source}]")
    print(f"\n  Inside «{dest['name']}»: {len(dest_dups)} duplicates, "
          f"{sum(e.playable is False for e in dest_entries) + dest_gone} greyed out.")
    if missing:
        rows = [_report_row("missing", "not in the destination", e) for e in missing]
        print(f"\nFull list of missing tracks:\n  {save_report('check_' + dest['name'], rows)}")


# --------------------------------------------------------------------------- #
#  Entry point
# --------------------------------------------------------------------------- #
def get_client_id(cli_value: str | None) -> str:
    if cli_value:
        write_private(CONFIG_FILE, json.dumps({"client_id": cli_value}))
        return cli_value
    if os.environ.get("SPOTIFY_CLIENT_ID"):
        return os.environ["SPOTIFY_CLIENT_ID"]
    if CONFIG_FILE.exists():
        cid = json.loads(CONFIG_FILE.read_text(encoding="utf-8")).get("client_id")
        if cid:
            return cid
    sys.exit("Missing the Client ID of your Spotify app. Run once with --client-id YOUR_CLIENT_ID (see README).")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog=APP_NAME,
                                 description="Merge and clean up Spotify playlists (duplicates and unavailable tracks).")
    ap.add_argument("playlist", nargs="?", help='Playlist to clean: name, link or ID, or "liked".')
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    ap.add_argument("--client-id", help="Client ID of your Spotify app (saved for next time).")
    ap.add_argument("--port", type=int, default=8888,
                    help="Local port for the login redirect (default 8888; must match the Redirect URI of your app).")
    ap.add_argument("--duplicates", choices=["exact", "recording", "similar"], default="recording",
                    help="exact: same track. recording (default): also the same recording on another "
                         "album/single/compilation (ISRC). similar: also same title+artist+length ±2 s.")
    ap.add_argument("--no-replace", action="store_true",
                    help="Remove unavailable tracks without looking for a playable version.")
    ap.add_argument("--apply", action="store_true", help="Make the changes (otherwise it's a dry run).")
    ap.add_argument("--name", help='Name of the new playlist (default "<playlist> (tidy)").')
    ap.add_argument("--overwrite", action="store_true",
                    help="With --apply: rewrite the same playlist instead of creating one (backs it up first).")
    ap.add_argument("--restore", metavar="BACKUP.json", help="Restore a playlist from a backup.")
    ap.add_argument("--no-cache", action="store_true", help="Read everything from Spotify again even if unchanged.")
    ap.add_argument("--recheck-unavailable", action="store_true",
                    help="Forget which tracks were greyed out in earlier runs and trust what Spotify says now.")
    g = ap.add_argument_group("merge (all your playlists + Liked Songs -> one)")
    g.add_argument("--merge", action="store_true", help="Merge everything into the --dest playlist.")
    g.add_argument("--check", action="store_true", help="Check that every track from your playlists is in --dest.")
    g.add_argument("--dest", default="All", help='Destination playlist (default "All"; created if missing).')
    g.add_argument("--exclude", nargs="+", metavar="NAME", help="Names of your playlists to leave out.")
    g.add_argument("--no-liked", action="store_true", help="Don't include Liked Songs.")
    return ap


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", line_buffering=True)
        except Exception:
            pass

    ap = build_parser()
    args = ap.parse_args()
    run = run_check if args.check else run_merge if args.merge else run_single if args.playlist else None
    if not (run or args.restore):
        ap.error('use --merge, --check, --restore, or give a playlist to clean (name, link or ID) or "liked".')

    api = Spotify(Auth(get_client_id(args.client_id), args.port))
    if args.restore:
        data = json.loads(Path(args.restore).read_text(encoding="utf-8"))
        print(f"Restoring «{data['name']}» with {len(data['uris'])} tracks…")
        overwrite(api, data["playlist_id"], data["uris"], data["name"])
        print("Restored.")
        return

    me_id = api.request("GET", "/me")["id"]
    cache = PlaylistCache(enabled=not args.no_cache)
    try:
        run(api, cache, args, me_id, list_playlists(api))
    finally:
        cache.save()


def cli() -> None:
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nCancelled.")
    except (SpotifyError, RuntimeError) as err:
        sys.exit(f"\nError: {err}")


if __name__ == "__main__":
    cli()
