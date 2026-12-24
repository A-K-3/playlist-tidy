"""Offline tests: pure logic plus the full flow against a fake Spotify API.

Run with:  python tests/test_offline.py   (or: python -m pytest tests)
"""
import contextlib
import io
import os
import sys
import tempfile
import types
from pathlib import Path

os.environ["PLAYLIST_TIDY_HOME"] = tempfile.mkdtemp(prefix="playlist-tidy-test-")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import playlist_tidy as P  # noqa: E402


def t(uri, name, artist, isrc=None, dur=200000, playable=True, album="A", restr=None, local=False):
    o = {"uri": uri, "type": "track", "name": name, "artists": [{"name": artist}], "album": {"name": album},
         "duration_ms": dur, "external_ids": {"isrc": isrc} if isrc else {}, "is_local": local}
    if playable is not None:
        o["is_playable"] = playable
    if restr:
        o["restrictions"] = {"reason": restr}
    return o


# --------------------------------------------------------------------------- pure logic
ROWS = [
    {"item": t("u:1", "Canción Uno", "Artista", "ES1"), "track": True},
    {"item": t("u:1", "Canción Uno", "Artista", "ES1"), "track": True},
    {"item": t("u:2", "Canción Uno", "Artista", "ES1", album="Greatest hits")},
    {"item": t("u:3", "Cancion Uno (feat. X) - Remastered 2011", "Artista", "ES9", dur=201500)},
    {"item": t("u:4", "Grey", "Other", "ES4", playable=False, restr="market")},
    {"item": t("u:5", "Grey no alt", "Other", "ES5", playable=False)},
    {"item": None, "track": True},
    {"item": t("local:1", "My demo", "Me", playable=None, local=True), "is_local": True},
    {"track": t("u:6", "Old format", "Old", "ES6")},
    {"item": t("u:7", "No data", "Z", "ES7", playable=None)},
    {"item": t("u:8", "日本の歌", "歌手", "JP1")},
    {"item": t("u:9", "Grey but present", "Q", "ES6", playable=False)},  # ISRC playable in u:6
]


class FakeFinder:
    disabled = False

    def __init__(self):
        self.calls = 0

    def __call__(self, e):
        self.calls += 1
        return P.entry_from(t("u:40", "Grey", "Other", "ES4")) if e.isrc == "ES4" else None


def test_analyze_levels():
    entries, gone = P.parse_rows(ROWS)
    for level, expected in [("exact", 7), ("recording", 6), ("similar", 5)]:
        finder = FakeFinder()
        a = P.analyze(entries, gone, finder, level)
        uris = [e.uri for e in a.final]
        assert len(a.final) == expected, (level, uris)
        assert "u:40" in uris and not {"u:4", "u:5", "u:9", "local:1"} & set(uris)
        assert (a.replaced, a.removed_unavailable, a.gone, a.local_files, a.unknown) == (1, 2, 1, 1, 1)
        assert finder.calls == 2, "u:9 must not be searched: its ISRC is already playable"
    a = P.analyze(entries, gone, None, "recording")
    assert "u:40" not in [e.uri for e in a.final] and a.removed_unavailable == 3


def test_helpers():
    assert P.parse_playlist_id("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=x") == "37i9dQZF1DXcBWIGoYBM5M"
    assert P.norm_text("Hey Jude - Remastered 2015") == P.norm_text("Hey Jude")
    assert P.norm_text("日本の歌") != ""


# --------------------------------------------------------------------------- fake API
DEST, ROCK, RAP, OTHER = "D" * 22, "A" * 22, "B" * 22, "F" * 22


class FakeApi:
    def __init__(self):
        self.calls = []
        self.pl = {
            DEST: {"name": "All", "owner": "me", "snap": 1, "items": []},
            ROCK: {"name": "Rock", "owner": "me", "snap": 1, "items": [
                t("u:a1", "R1", "X", "I1"), t("u:a2", "R2", "X", "I2"), t("u:dup", "D", "Y", "ID")]},
            RAP: {"name": "Rap", "owner": "me", "snap": 1, "items": [
                t("u:dup", "D", "Y", "ID"), t("u:b2", "G", "Z", "IG", playable=False), t("u:b3", "D alb", "Y", "ID")]},
            OTHER: {"name": "Someone else's", "owner": "other", "snap": 1, "items": [t("u:f", "F", "F")]},
        }
        self.liked = [t("u:l1", "L1", "W", "IL1"), t("u:a1", "R1", "X", "I1")]

    def _meta(self, pid):
        p = self.pl[pid]
        return {"id": pid, "name": p["name"], "owner": {"id": p["owner"]}, "snapshot_id": f"s{p['snap']}",
                "description": p.get("description", ""), "collaborative": False,
                "external_urls": {"spotify": f"https://example/{pid}"}}

    def _all(self):
        return [o for p in self.pl.values() for o in p["items"]] + self.liked

    def request(self, method, path, params=None, body=None):
        self.calls.append((method, path))
        if path == "/me":
            return {"id": "me"}
        if method == "POST" and path == "/me/playlists":
            new = f"N{len(self.pl):021d}"
            self.pl[new] = {"name": body["name"], "owner": "me", "snap": 1, "items": [],
                            "description": body["description"]}
            return self._meta(new)
        pid = path.split("/")[2]
        if method in ("POST", "PUT") and path.endswith("/items"):
            p = self.pl[pid]
            objs = [next(o for o in self._all() if o["uri"] == u) for u in body["uris"]]
            p["items"] = objs if method == "PUT" else p["items"] + objs
            p["snap"] += 1
            return {"snapshot_id": f"s{p['snap']}"}
        if method == "DELETE" and path.endswith("/items"):
            p = self.pl[pid]
            gone = {x["uri"] for x in body["items"]}
            p["items"] = [o for o in p["items"] if o["uri"] not in gone]
            p["snap"] += 1
            return {"snapshot_id": f"s{p['snap']}"}
        raise AssertionError(f"unexpected call {method} {path}")

    def paginate(self, path, params):
        self.calls.append(("GET", path))
        if path == "/me/playlists":
            return [self._meta(pid) for pid in self.pl]
        if path == "/me/tracks":
            return [{"track": o} for o in self.liked]
        pid = path.split("/")[2]
        if self.pl[pid]["owner"] != "me":
            raise P.SpotifyError(403, "no", "GET", path)
        return [{"item": o, "track": True} for o in self.pl[pid]["items"]]


def args(**kw):
    d = dict(duplicates="recording", no_replace=True, apply=False, name=None, overwrite=False, no_cache=False,
             merge=False, check=False, dest="All", exclude=None, no_liked=False, playlist=None,
             recheck_unavailable=False)
    d.update(kw)
    return types.SimpleNamespace(**d)


def run(fn, api, a):
    cache = P.PlaylistCache(enabled=not a.no_cache)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        fn(api, cache, a, "me", P.list_playlists(api))
    cache.save()
    return out.getvalue()


def item_reads(api):
    return sum(1 for m, p in api.calls if m == "GET" and p.endswith("/items"))


def test_full_flow():
    api = FakeApi()
    out = run(P.run_merge, api, args())
    assert "DRY RUN" in out and api.pl[DEST]["items"] == [], out

    api.calls.clear()
    run(P.run_merge, api, args(apply=True))
    assert [o["uri"] for o in api.pl[DEST]["items"]] == ["u:l1", "u:a1", "u:a2", "u:dup"]
    assert item_reads(api) == 0, "unchanged playlists must come from the cache"

    api.calls.clear()
    out = run(P.run_merge, api, args(apply=True))
    assert "Nothing to change" in out and item_reads(api) == 0, out

    api.pl[ROCK]["items"].append(t("u:new", "New", "N", "IN"))
    api.pl[ROCK]["snap"] += 1
    out = run(P.run_merge, api, args(apply=True))
    assert "Adding 1" in out and api.pl[DEST]["items"][-1]["uri"] == "u:new", out

    # A track goes grey: it is removed in place (DELETE, no PUT), the rest keep their position.
    api.calls.clear()
    api.pl[ROCK]["items"][1]["is_playable"] = False
    api.pl[ROCK]["snap"] += 1
    out = run(P.run_merge, api, args(apply=True))
    assert [o["uri"] for o in api.pl[DEST]["items"]] == ["u:l1", "u:a1", "u:dup", "u:new"], out
    assert ("DELETE", f"/playlists/{DEST}/items") in api.calls and not any(m == "PUT" for m, _ in api.calls)
    history = (P.REPORTS_DIR / "All_history.csv").read_text(encoding="utf-8-sig")
    assert ",added," in history and ",removed,R2," in history, history

    # Spotify says it's playable again: it stays out until --recheck-unavailable.
    api.pl[ROCK]["items"][1]["is_playable"] = True
    api.pl[ROCK]["snap"] += 1
    out = run(P.run_merge, api, args(apply=True))
    assert "Nothing to change" in out, out
    out = run(P.run_merge, api, args(apply=True, recheck_unavailable=True))
    assert "Adding 1" in out and api.pl[DEST]["items"][-1]["uri"] == "u:a2", out

    out = run(P.run_check, api, args(check=True))
    assert "0  MISSING" in out and "greyed out" in out, out
    api.pl[DEST]["items"].pop(0)
    api.pl[DEST]["snap"] += 1
    out = run(P.run_check, api, args(check=True))
    assert "1  MISSING" in out and "L1" in out, out

    run(P.run_single, api, args(playlist="Rap", apply=True))
    new = next(p for p in api.pl.values() if p["name"] == "Rap (tidy)")
    assert [o["uri"] for o in new["items"]] == ["u:dup"] and P.MARKER in new["description"], new
    out = run(P.run_merge, api, args())
    assert "Rap (tidy)" not in out, "playlists created by the tool must not be merged again"

    out = run(P.run_single, api, args(playlist="Rap", apply=True, overwrite=True))
    assert [o["uri"] for o in api.pl[RAP]["items"]] == ["u:dup"] and "--restore" in out, out


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok  {name}")
    print("All tests passed.")
