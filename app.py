"""Onion Player: a local YouTube Music player.

ytmusicapi reads your library and playlists, yt-dlp finds the audio stream,
and this server hands that audio to the browser. It only listens on
127.0.0.1, because it uses your YouTube login.
"""
import asyncio
import json
import functools
import subprocess
import uuid
from playlist_backups import BackupStore, batches
import mimetypes
import os
import queue
import random
import re
import secrets
import shutil
import sys
import threading
import time
from pathlib import Path

import httpx
import yt_dlp
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from ytmusicapi import YTMusic
from ytmusicapi.auth.browser import setup_browser

BASE = Path(__file__).parent

# Started without a console window (pythonw, see "Onion Player.vbs")? Then there is nowhere to print,
# so write to a log file instead. This also keeps the web server from crashing on a missing console.
if sys.stdout is None or sys.stderr is None:
    _log = open(BASE / "onion.log", "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or _log
    sys.stderr = sys.stderr or _log
    print(f"--- started {time.strftime('%Y-%m-%d %H:%M:%S')}")

mimetypes.add_type("application/manifest+json", ".webmanifest")
AUTH_FILE = BASE / "browser.json"            # ytmusicapi login, created from the setup screen
AUTO_COOKIES = BASE / "cookies.auto.txt"     # same login, converted for yt-dlp
MANUAL_COOKIES = BASE / "cookies.txt"        # optional: your own exported cookies, wins over the above
CONFIG_FILE = BASE / "config.json"           # optional settings, see README
CACHE_DIR = BASE / "cache"
CACHE_DIR.mkdir(exist_ok=True)

STREAM_TTL = 90 * 60          # resolved stream URLs live for hours, we reuse them for 90 minutes
PORT = int(os.environ.get("ONION_PORT", "8765"))

app = FastAPI(title="Onion Player")


# All playlist edits and syncs share a lock, so a stale background sync cannot
# overwrite an edit's cache. Snapshots are completed before contacting YouTube to edit.
_edit_lock = threading.RLock()
backups = BackupStore(BASE / "backups")

def serialized_edit(fn):
    @functools.wraps(fn)
    def run(*args, **kwargs):
        with _edit_lock:
            return fn(*args, **kwargs)
    return run

def snapshot(pid, reason):
    try:
        data = fetch_playlist(pid, None)
        saved = backups.save(data, reason)
        write_cache(pid, data)
        return saved
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, "Nothing was changed: could not save a complete playlist backup. " + str(exc)[:180])

# ---------------------------------------------------------------- helpers

def load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def safe_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
        raise HTTPException(400, "Bad id")
    return value


def api_error(exc: Exception, account_level: bool = False) -> HTTPException:
    """Only a failure of an account-wide request means the login is bad. A single playlist can fail
    for its own reasons (removed, podcast, no access), and must not send you back to the login screen."""
    msg = str(exc)
    logged_out_page = "singleColumnBrowseResultsRenderer" in msg   # YouTube's answer to a request it sees as signed out
    if account_level and (any(code in msg for code in ("401", "403")) or "authentication" in msg.lower() or logged_out_page):
        return HTTPException(401, "YouTube Music rejected the saved login. Paste fresh headers.")
    return HTTPException(502, msg[:300] or exc.__class__.__name__)


@app.middleware("http")
async def only_local_hosts(request: Request, call_next):
    # Blocks DNS-rebinding tricks: only answer requests addressed to this computer.
    host = request.headers.get("host", "").rsplit(":", 1)[0].strip("[]")
    if host not in ("127.0.0.1", "localhost", "::1"):
        return PlainTextResponse("Forbidden", status_code=403)
    return await call_next(request)


# ---------------------------------------------------------------- YouTube Music side

_yt: YTMusic | None = None
_yt_lock = threading.Lock()


def get_yt() -> YTMusic:
    global _yt
    if _yt is None:
        if not AUTH_FILE.exists():
            raise HTTPException(401, "Not connected to YouTube Music yet.")
        yt = YTMusic(str(AUTH_FILE))
        yt._session.hooks["response"].append(lambda resp, *a, **kw: keep_rotated_cookies(yt, resp))
        _yt = yt
    return _yt


_cookie_lock = threading.Lock()


def keep_rotated_cookies(yt: YTMusic, resp) -> None:
    """YouTube keeps swapping some login cookies for new ones (Set-Cookie on ordinary responses).
    The pasted headers are only a snapshot, so without this the saved login slowly goes stale and
    you have to paste it again. Merge what YouTube sends back into browser.json and cookies.auto.txt."""
    try:
        fresh = {c.name: c.value for c in resp.cookies if "youtube.com" in (c.domain or "")}
        if not fresh:
            return
        with _cookie_lock:
            parts = [p.strip() for p in yt.base_headers["cookie"].split(";") if p.strip()]
            current = {n: v for n, _, v in (p.partition("=") for p in parts)}
            changed = {n: v for n, v in fresh.items() if n in current and current[n] != v}
            if not changed:
                return
            current.update(changed)
            cookie = "; ".join(f"{n}={v}" for n, v in current.items())
            yt.base_headers["cookie"] = cookie
            data = json.loads(AUTH_FILE.read_text("utf-8"))
            key = next(k for k in data if k.lower() == "cookie")
            data[key] = cookie
            AUTH_FILE.write_text(json.dumps(data, indent=4), "utf-8")
            write_auto_cookies(cookie)
    except Exception as exc:
        print("Could not save refreshed cookies:", exc)


def artist_list(artists) -> list[dict]:
    """[{name, id}] for the artists of a song. The id is what the artist page needs (some songs have none)."""
    out = []
    for x in artists or []:
        if isinstance(x, dict) and x.get("name"):
            out.append({"name": x["name"], "id": x.get("id")})
    return out


def simplify(t: dict) -> dict:
    thumbs = t.get("thumbnails") or []
    album = t.get("album") or {}
    video_id = t.get("videoId")
    return {
        "id": video_id,
        "title": t.get("title") or "",
        "artists": ", ".join(a["name"] for a in (t.get("artists") or []) if a.get("name")),
        "artistList": artist_list(t.get("artists")),
        "album": album.get("name") or "",
        "albumId": album.get("id"),
        "duration": t.get("duration_seconds") or 0,
        "art": thumbs[-1]["url"] if thumbs else None,
        "ok": bool(video_id) and t.get("isAvailable", True) is not False,
        "type": t.get("videoType"),
        "sid": t.get("setVideoId"),   # this song's entry in the playlist; YouTube needs it to remove the song
    }


def cache_path(name: str) -> Path:
    return CACHE_DIR / f"{name}.json"


def read_cache(name: str):
    try:
        return json.loads(cache_path(name).read_text("utf-8"))
    except (OSError, ValueError):
        return None


def write_cache(name: str, data) -> None:
    tmp = cache_path(name).with_suffix("." + uuid.uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    tmp.replace(cache_path(name))


def fetch_playlists() -> dict:
    yt = get_yt()
    with _yt_lock:
        items = yt.get_library_playlists(limit=None)
    if not items and len((read_cache("_playlists") or {}).get("playlists") or []) > 1:
        # a stale login gets an empty library back instead of an error: keep the saved list and ask for a new login
        raise HTTPException(401, "YouTube Music returned no playlists. The saved login has probably expired. Paste fresh headers.")
    out = [{"id": "LM", "title": "Liked songs", "count": None}]
    seen = {"LM", "SE", "RDPN"}   # SE = "Episodes for later", RDPN = "New Episodes": podcasts, not music
    for p in items:
        pid = p.get("playlistId")
        if not pid or pid in seen:
            continue
        seen.add(pid)
        out.append({"id": pid, "title": p.get("title") or "Untitled", "count": p.get("count")})
    return {"playlists": out, "fetched": int(time.time())}


def is_album(pid: str) -> bool:
    return pid.startswith("MPRE")   # album browse ids look like MPREb_…


def fetch_album(bid: str) -> dict:
    """An album, shaped like a playlist, so the page can open it the same way."""
    yt = get_yt()
    with _yt_lock:
        a = yt.get_album(bid)
    now = int(time.time())
    thumbs = a.get("thumbnails") or []
    art = thumbs[-1]["url"] if thumbs else None
    title = a.get("title") or "Album"
    names = lambda lst: ", ".join(x["name"] for x in (lst or []) if x.get("name"))
    tracks = []
    for t in a.get("tracks") or []:
        vid = t.get("videoId")
        tracks.append({
            "id": vid,
            "title": t.get("title") or "",
            "artists": names(t.get("artists")) or names(a.get("artists")),
            "artistList": artist_list(t.get("artists")) or artist_list(a.get("artists")),
            "album": title,
            "albumId": bid,
            "duration": t.get("duration_seconds") or 0,
            "art": art,
            "ok": bool(vid) and t.get("isAvailable", True) is not False,
            "type": t.get("videoType"),
            "sid": None,
        })
    artists = names(a.get("artists"))
    year = str(a.get("year") or "")
    byline = " · ".join(x for x in (artists, year) if x)
    seconds = sum(t["duration"] for t in tracks)
    return {
        "id": bid, "title": title, "byline": byline, "fetched": now, "checked": now, "count": len(tracks), "tracks": tracks,
        # what the album page shows above the songs
        "album": {
            "type": a.get("type") or "Album",       # Album, EP, Single
            "artists": artists,
            "artistList": artist_list(a.get("artists")),
            "year": year,
            "cover": art,
            "seconds": seconds,
            "explicit": bool(a.get("isExplicit")),
            "description": (a.get("description") or "")[:1200],
            "playlistId": a.get("audioPlaylistId"),   # what YouTube Music needs to add the album to your library
        },
    }


def is_artist(pid: str) -> bool:
    return pid.startswith("UC") or pid.startswith("MPLA")


def fetch_artist(cid: str) -> dict:
    """An artist page: top songs, albums, singles and similar artists. Songs are shaped like a playlist's."""
    yt = get_yt()
    with _yt_lock:
        a = yt.get_artist(cid)
    now = int(time.time())

    def thumb(x):
        th = (x or {}).get("thumbnails") or []
        return th[-1]["url"] if th else None

    def releases(section: str) -> list[dict]:
        sec = a.get(section) or {}
        items = sec.get("results") or []
        if sec.get("browseId") and sec.get("params"):   # the page only shows a few: ask for all of them
            try:
                with _yt_lock:
                    items = yt.get_artist_albums(sec["browseId"], sec["params"], limit=None) or items
            except Exception as exc:
                print(f"artist {section} list failed: {exc.__class__.__name__}: {str(exc)[:200]}")
        return [{"id": i["browseId"], "title": i.get("title") or "", "year": str(i.get("year") or ""),
                 "type": i.get("type") or ("Single" if section == "singles" else "Album"), "art": thumb(i)}
                for i in items if i.get("browseId")]

    name = a.get("name") or "Artist"
    songs = a.get("songs") or {}
    tracks = []
    if songs.get("browseId"):   # the full song list is a playlist: take its first 50 (with durations)
        try:
            pl_id = songs["browseId"].removeprefix("VL")
            with _yt_lock:
                tracks = [simplify(t) for t in (yt.get_playlist(pl_id, limit=50).get("tracks") or [])]
        except Exception as exc:
            print(f"artist songs list failed: {exc.__class__.__name__}: {str(exc)[:200]}")
    if not tracks:
        for t in songs.get("results") or []:
            vid = t.get("videoId")
            al = t.get("album")
            tracks.append({
                "id": vid, "title": t.get("title") or "", "artists": name, "artistList": [{"name": name, "id": cid}],
                "album": (al.get("name") if isinstance(al, dict) else al) or "", "albumId": al.get("id") if isinstance(al, dict) else None,
                "duration": t.get("duration_seconds") or 0, "art": thumb(t), "ok": bool(vid), "type": None, "sid": None,
            })
    stats = " · ".join(x for x in (
        (a.get("subscribers") + " subscribers") if a.get("subscribers") else "",
        (a.get("monthlyListeners") + " monthly listeners") if a.get("monthlyListeners") else "") if x)
    return {
        "id": cid, "title": name, "fetched": now, "checked": now, "count": len(tracks), "tracks": tracks,
        "artist": {
            "name": name, "stats": stats, "views": a.get("views") or "", "image": thumb(a),
            "description": (a.get("description") or "")[:1500],
            "albums": releases("albums"), "singles": releases("singles"),
            "related": [{"id": r["browseId"], "title": r.get("title") or "", "subscribers": r.get("subscribers") or "", "art": thumb(r)}
                        for r in (a.get("related") or {}).get("results") or [] if r.get("browseId")],
        },
    }


EPISODE_TYPE = "MUSIC_VIDEO_TYPE_PODCAST_EPISODE"
EPISODE_LISTS = {"RDPN": "New episodes", "SE": "Episodes for later"}   # YouTube Music's own episode lists
PODCAST_EPISODES = 500    # newest episodes read per podcast; very long-running shows have thousands


def is_podcast(pid: str) -> bool:
    return pid.startswith("MPSP")   # podcast browse ids look like MPSPPL…


def is_episode_list(pid: str) -> bool:
    return pid in EPISODE_LISTS


def text_seconds(text) -> int:
    """'1 hr 5 min', '25 min', '45 sec' or '1:02:03' as seconds. Episode lengths only come as text."""
    s = str(text or "").strip().lower()
    if not s:
        return 0
    if re.fullmatch(r"\d+(:\d{1,2}){1,2}", s):
        secs = 0
        for part in s.split(":"):
            secs = secs * 60 + int(part)
        return secs
    if "left" in s:   # "12 min left": a part-played episode, its full length isn't given
        return 0
    secs = 0
    for n, unit in re.findall(r"(\d+)\s*(h|m|s)", s):
        secs += int(n) * {"h": 3600, "m": 60, "s": 1}[unit]
    return secs


def simplify_episode(e: dict, show: str = "", show_id: str | None = None, art: str | None = None) -> dict:
    """An episode, shaped like a playlist song. The podcast stands in for the artist, so clicking it opens the podcast."""
    thumbs = e.get("thumbnails") or []
    vid = e.get("videoId")
    pod = e.get("podcast") if isinstance(e.get("podcast"), dict) else {}
    show = show or pod.get("name") or ""
    show_id = show_id or pod.get("id")
    return {
        "id": vid,
        "title": e.get("title") or "",
        "artists": show,
        "artistList": [{"name": show, "id": show_id}] if show else [],
        "album": "",
        "albumId": None,
        "duration": text_seconds(e.get("duration")),
        "art": thumbs[-1]["url"] if thumbs else art,
        "ok": bool(vid) and e.get("isAvailable", True) is not False,
        "type": EPISODE_TYPE,
        "sid": None,
        "date": e.get("date") or "",
        "desc": (e.get("description") or "")[:400],
    }


def fetch_podcast(pid: str) -> dict:
    """A podcast, shaped like a playlist (newest episode first), so the page opens it like an album."""
    yt = get_yt()
    with _yt_lock:
        p = yt.get_podcast(pid, limit=PODCAST_EPISODES)
    now = int(time.time())
    thumbs = p.get("thumbnails") or []
    art = thumbs[-1]["url"] if thumbs else None
    title = p.get("title") or "Podcast"
    author = p.get("author") or {}
    tracks = [simplify_episode(e, title, pid, art) for e in p.get("episodes") or []]
    return {
        "id": pid, "title": title, "byline": author.get("name") or "", "fetched": now, "checked": now,
        "count": len(tracks), "tracks": tracks,
        "podcast": {
            "author": author.get("name") or "",
            "cover": art,
            "description": (p.get("description") or "")[:1500],
            "saved": bool(p.get("saved")),
            "playlistId": pid.removeprefix("MPSP"),   # what YouTube Music needs to add the podcast to your library
        },
    }


def read_episodes_playlist(yt, pid: str) -> list:
    """The episodes of New episodes, each with its podcast. ytmusicapi's get_episodes_playlist leaves out the podcast,
    which YouTube Music sends as the row's second title."""
    from ytmusicapi.navigation import MUSIC_SHELF, SECTION_LIST_ITEM, TWO_COLUMN_RENDERER, nav
    from ytmusicapi.parsers.podcasts import parse_episode
    response = yt._send_request("browse", {"browseId": "VL" + pid})
    shelf = nav(response, [*TWO_COLUMN_RENDERER, "secondaryContents", *SECTION_LIST_ITEM, *MUSIC_SHELF])
    out = []
    for c in shelf.get("contents") or []:
        row = c.get("musicMultiRowListItemRenderer")
        if not row:
            continue
        e = parse_episode(row)
        show = ((row.get("secondTitle") or {}).get("runs") or [{}])[0]
        if show.get("text"):
            e["podcast"] = {"name": show["text"], "id": _find_key(show.get("navigationEndpoint") or {}, "browseId")}
        out.append(e)
    return out


def fetch_episode_list(pid: str) -> dict:
    """New episodes (from the podcasts in your library) or Episodes for later."""
    yt = get_yt()
    try:
        if pid != "RDPN":   # Episodes for later comes as an ordinary playlist shelf
            raise LookupError("not an episodes shelf")
        with _yt_lock:
            data = read_episodes_playlist(yt, pid)
        tracks = [simplify_episode(e) for e in data]
    except HTTPException:
        raise
    except Exception as exc:   # the page layout ytmusicapi expects is only documented for New episodes: read it as a playlist instead
        if pid == "RDPN":
            print(f"episode list {pid} failed: {exc.__class__.__name__}: {str(exc)[:200]}")
        with _yt_lock:
            data = yt.get_playlist(pid, limit=None)
        tracks = [{**simplify(t), "type": EPISODE_TYPE} for t in data.get("tracks") or []]
    now = int(time.time())
    return {"id": pid, "title": EPISODE_LISTS[pid], "fetched": now, "checked": now, "count": len(tracks), "tracks": tracks}


def fetch_playlist(pid: str, cached: dict | None = None) -> dict:
    """Downloads a playlist. With a saved copy, first asks for just the first page (one request):
    if the song count and the first songs are the same, the saved copy is kept."""
    yt = get_yt()
    now = int(time.time())
    if cached and cached.get("count") is not None:
        try:
            with _yt_lock:
                head = yt.get_playlist(pid, limit=0)   # limit=0: first page only, no follow-up requests
            ids = [t.get("videoId") for t in head.get("tracks") or []]
            if head.get("trackCount") == cached["count"] and ids == [t["id"] for t in cached["tracks"][:len(ids)]]:
                return {**cached, "checked": now}
        except Exception:
            pass   # anything odd: fall through to a full download
    with _yt_lock:
        data = yt.get_playlist(pid, limit=None)
    return {
        "id": pid,
        "title": "Liked songs" if pid == "LM" else (data.get("title") or "Playlist"),
        "fetched": now,
        "checked": now,
        "count": data.get("trackCount"),
        "description": data.get("description") or "",
        "privacy": data.get("privacy") or "PRIVATE",
        "tracks": [simplify(t) for t in data.get("tracks") or []],
    }


@app.get("/api/status")
def status():
    return {"authenticated": AUTH_FILE.exists()}


class SetupBody(BaseModel):
    headers: str


def curl_to_headers(text: str) -> str:
    """Turns 'Copy as cURL (bash)' from Chrome/Edge into plain 'name: value' header lines."""
    lines = [m.group(1) for m in re.finditer(r"(?:-H|--header)\s+'([^']*)'", text)]
    cookie = re.search(r"(?:-b|--cookie)\s+'([^']*)'", text)
    if cookie:
        lines.append("cookie: " + cookie.group(1))
    return "\n".join(lines)


@app.post("/api/setup")
def setup(body: SetupBody):
    global _yt
    raw = body.headers.strip()
    if raw.lower().startswith("curl"):
        raw = curl_to_headers(raw.replace("\\\r\n", " ").replace("\\\n", " "))
    try:
        setup_browser(filepath=str(AUTH_FILE), headers_raw=raw)
    except Exception as exc:
        raise HTTPException(400, str(exc)[:400])
    _yt = None
    try:
        with _yt_lock:
            get_yt().get_account_info()   # fails when YouTube treats the request as signed out
    except Exception as exc:
        AUTH_FILE.unlink(missing_ok=True)
        _yt = None
        raise HTTPException(400, "YouTube Music did not accept those headers. Make sure you were signed in "
                                 "and copied a request to music.youtube.com. (" + str(exc)[:160] + ")")
    # Reuse the same login for yt-dlp, so playback runs as your Premium account.
    try:
        cookie = next(v for k, v in json.loads(AUTH_FILE.read_text("utf-8")).items() if k.lower() == "cookie")
        write_auto_cookies(cookie)
    except Exception:
        pass
    return {"ok": True}


def write_auto_cookies(cookie_header: str) -> None:
    expiry = int(time.time()) + 365 * 24 * 3600
    lines = ["# Netscape HTTP Cookie File"]
    for part in cookie_header.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name:
            lines.append(f".youtube.com\tTRUE\t/\tTRUE\t{expiry}\t{name}\t{value}")
    AUTO_COOKIES.write_text("\n".join(lines) + "\n", "utf-8")


def synced_times(items: list[dict]) -> dict:
    """When each playlist was last saved or checked, from the cache files' timestamps."""
    out = {}
    for p in items:
        try:
            out[p["id"]] = int(cache_path(p["id"]).stat().st_mtime)
        except OSError:
            pass
    return out


@app.get("/api/playlists")
@serialized_edit
def playlists(refresh: int = 0):
    if not refresh:
        cached = read_cache("_playlists")
        if cached:
            return {**cached, "cached": True, "synced": synced_times(cached["playlists"])}
    try:
        data = fetch_playlists()
    except HTTPException:
        raise
    except Exception as exc:
        raise api_error(exc, account_level=True)
    write_cache("_playlists", data)
    return {**data, "cached": False, "synced": synced_times(data["playlists"])}


@app.get("/api/playlist/{pid}")
@serialized_edit
def playlist(pid: str, refresh: int = 0, full: int = 0):
    """No flags: the saved copy if there is one. refresh=1: check for changes (one request when
    nothing changed). full=1 as well: download everything again."""
    safe_id(pid)
    cached = read_cache(pid)
    if cached and is_album(pid) and "playlistId" not in (cached.get("album") or {}):
        cached = None   # saved by an older version, without the details the album page needs
    if cached and not refresh:
        return {**cached, "cached": True}
    if cached and is_album(pid) and not full:
        return {**cached, "checked": int(time.time()), "cached": False}   # albums don't change
    if cached and is_artist(pid) and not full and time.time() - cached.get("fetched", 0) < 7 * 24 * 3600:
        return {**cached, "checked": int(time.time()), "cached": False}   # artist pages: look again after a week
    if cached and (is_podcast(pid) or is_episode_list(pid)) and not full and time.time() - cached.get("fetched", 0) < 30 * 60:
        return {**cached, "checked": int(time.time()), "cached": False}   # podcasts: look for new episodes every half hour
    try:
        if is_album(pid):
            data = fetch_album(pid)
        elif is_artist(pid):
            data = fetch_artist(pid)
        elif is_podcast(pid):
            data = fetch_podcast(pid)
        elif is_episode_list(pid):
            data = fetch_episode_list(pid)
        else:
            data = fetch_playlist(pid, None if full else cached)
    except HTTPException:
        raise
    except Exception as exc:
        raise api_error(exc, account_level=(pid == "LM"))
    write_cache(pid, data)
    return {**data, "cached": False}


@app.get("/api/cached")
def all_cached():
    """Every playlist already synced to disk, for searching across all of them."""
    listing = (read_cache("_playlists") or {}).get("playlists") or []
    out = []
    for p in listing:
        data = read_cache(p["id"])
        if data and data.get("tracks"):
            out.append({"id": p["id"], "title": data.get("title") or p["title"], "tracks": data["tracks"]})
    return {"playlists": out}


@app.get("/api/search")
def search_music(q: str = "", songs: int = 30, albums: int = 12, artists: int = 8, podcasts: int = 8):
    """Searches all of YouTube Music (not just your library): songs, albums (incl. EPs and singles), artists and podcasts.
    Songs come back shaped like playlist songs, so they play, like and open menus like any other row."""
    q = q.strip()[:200]
    if len(q) < 2:
        raise HTTPException(400, "Type at least two characters.")
    yt = get_yt()

    def run(kind: str, limit: int) -> list[dict]:
        try:
            with _yt_lock:
                return yt.search(q, filter=kind, limit=max(1, min(limit, 50))) or []
        except HTTPException:
            raise
        except Exception as exc:
            if kind == "songs":
                raise   # no songs at all means the search itself failed: report it
            print(f"search {kind} failed: {exc.__class__.__name__}: {str(exc)[:200]}")
            return []   # a failed albums/artists shelf shouldn't hide the songs

    def thumb(x):
        th = (x or {}).get("thumbnails") or []
        return th[-1]["url"] if th else None

    try:
        raw_songs = run("songs", songs)
        raw_albums = run("albums", albums)
        raw_artists = run("artists", artists)
        raw_podcasts = run("podcasts", podcasts)
    except HTTPException:
        raise
    except Exception as exc:
        raise api_error(exc, account_level=True)

    return {
        "q": q,
        "songs": [simplify(t) for t in raw_songs if t.get("videoId")],
        "albums": [{
            "id": a["browseId"], "title": a.get("title") or "", "type": a.get("type") or "Album",
            "year": str(a.get("year") or ""),
            "artists": ", ".join(x["name"] for x in (a.get("artists") or []) if isinstance(x, dict) and x.get("name")),
            "art": thumb(a),
        } for a in raw_albums if a.get("browseId")],
        "artists": [{
            "id": a["browseId"], "title": a.get("artist") or "", "art": thumb(a),
        } for a in raw_artists if a.get("browseId")],
        "podcasts": [{
            "id": p["browseId"], "title": p.get("title") or "", "art": thumb(p),
        } for p in raw_podcasts if str(p.get("browseId") or "").startswith("MPSP")],
    }


def simplify_watch(t: dict) -> dict:
    """A song from a radio / 'up next' list, shaped like a playlist song (these have a 'length' text and a single 'thumbnail' list)."""
    thumbs = t.get("thumbnail") or t.get("thumbnails") or []
    album = t.get("album") or {}
    secs = t.get("duration_seconds") or 0
    if not secs and t.get("length"):
        try:
            for part in str(t["length"]).split(":"):
                secs = secs * 60 + int(part)
        except ValueError:
            secs = 0
    vid = t.get("videoId")
    return {
        "id": vid, "title": t.get("title") or "", "artists": ", ".join(a["name"] for a in (t.get("artists") or []) if a.get("name")),
        "artistList": artist_list(t.get("artists")), "album": album.get("name") or "", "albumId": album.get("id"),
        "duration": secs, "art": thumbs[-1]["url"] if thumbs else None, "ok": bool(vid), "type": t.get("videoType"), "sid": None,
    }


_suggest_cache: dict[str, tuple[float, list]] = {}
SUGGEST_TTL = 6 * 3600


@app.get("/api/suggest/{pid}")
def suggest(pid: str, refresh: int = 0):
    """Songs you might like to add to a playlist: YouTube Music's own suggestions for playlists you own, the radio of the whole
    playlist, and the radio of a few songs picked from it. Songs already in the playlist are left out."""
    safe_id(pid)
    if is_album(pid) or is_artist(pid) or is_podcast(pid) or is_episode_list(pid):
        return {"songs": []}
    tracks = (read_cache(pid) or {}).get("tracks") or []
    have = {t.get("id") for t in tracks}
    hit = _suggest_cache.get(pid)
    if hit and not refresh and time.time() - hit[0] < SUGGEST_TTL:
        return {"songs": [t for t in hit[1] if t["id"] not in have], "cached": True}   # minus what was added since
    yt = get_yt()
    pool = [t for t in tracks if t.get("ok") and t.get("id")]
    seeds = random.sample(pool, min(4, len(pool)))
    song_radios: list[list[dict]] = []   # radios of single songs from this playlist: they stay close to those songs
    others: list[list[dict]] = []        # YouTube's own suggestions and the playlist radio: black boxes that may lean on your whole taste
    errors: list[str] = []

    def attempt(label: str, into: list, fn):
        try:
            with _yt_lock:
                into.append(fn())
        except HTTPException:
            raise
        except Exception as exc:
            errors.append(f"{label}: {exc.__class__.__name__}: {str(exc)[:160]}")
            print(f"suggest {label} failed: {exc.__class__.__name__}: {str(exc)[:200]}")

    for sd in seeds:
        attempt("song radio", song_radios, lambda sd=sd: [simplify_watch(t) for t in yt.get_watch_playlist(videoId=sd["id"], radio=True, limit=25).get("tracks") or []])
    if pid != "LM":   # YouTube Music only offers its own suggestions on playlists you own
        attempt("suggestions", others, lambda: [simplify(t) for t in yt.get_playlist(pid, limit=0, suggestions_limit=30).get("suggestions") or []])
    attempt("playlist radio", others, lambda: [simplify_watch(t) for t in yt.get_watch_playlist(playlistId=pid, radio=True, limit=40).get("tracks") or []])

    # A song that shows up in several radios (or in YouTube's own lists too) fits the playlist best, so those go first.
    votes: dict[str, int] = {}
    for src in song_radios + others:
        for vid in {t["id"] for t in src if t["id"]}:
            votes[vid] = votes.get(vid, 0) + 1

    def mix(sources: list[list[dict]], seen: set) -> list[dict]:
        out = []
        for rank in range(max((len(x) for x in sources), default=0)):   # one from each source in turn
            for src in sources:
                if rank < len(src):
                    t = src[rank]
                    if t["id"] and t["ok"] and t["id"] not in seen:
                        seen.add(t["id"]); out.append(t)
        return out

    seen = set(have)
    songs = sorted(mix(song_radios, seen), key=lambda t: -votes.get(t["id"], 0))[:30]
    songs += mix(others, seen)[: 40 - len(songs)]   # fill up with YouTube's own picks
    if not songs and errors:
        raise HTTPException(502, errors[0])
    _suggest_cache[pid] = (time.time(), songs)
    return {"songs": songs, "cached": False}


def album_entry(bid: str, data: dict) -> dict:
    al = data.get("album") or {}
    return {"id": bid, "title": data.get("title") or "", "artists": al.get("artists") or "", "year": al.get("year") or "",
            "type": al.get("type") or "Album", "art": al.get("cover")}


@app.get("/api/albums")
def favorite_albums(refresh: int = 0):
    """The albums in your YouTube Music library: the favorites list."""
    if not refresh:
        cached = read_cache("_albums")
        if cached:
            return {**cached, "cached": True}
    try:
        with _yt_lock:
            items = get_yt().get_library_albums(limit=None, order="recently_added")
    except HTTPException:
        raise
    except Exception as exc:
        raise api_error(exc, account_level=True)
    if not items and (read_cache("_albums") or {}).get("albums"):
        # a stale login gets an empty library back instead of an error: don't wipe the saved favorites
        raise HTTPException(401, "YouTube Music returned no albums. The saved login has probably expired. Paste fresh headers.")
    out = []
    for it in items:
        bid = it.get("browseId")
        if not bid:
            continue
        thumbs = it.get("thumbnails") or []
        out.append({
            "id": bid, "title": it.get("title") or "",
            "artists": ", ".join(x["name"] for x in (it.get("artists") or []) if x.get("name")),
            "year": str(it.get("year") or ""), "type": it.get("type") or "Album",
            "art": thumbs[-1]["url"] if thumbs else None,
        })
    data = {"albums": out, "fetched": int(time.time())}
    write_cache("_albums", data)
    return {**data, "cached": False}


class FavBody(BaseModel):
    id: str
    favorite: bool


@app.post("/api/albumfav")
def favorite_album(body: FavBody):
    """Adds the album to your YouTube Music library (or takes it out). This is the favorites list."""
    bid = safe_id(body.id)
    if not is_album(bid):
        raise HTTPException(400, "Not an album.")
    data = read_cache(bid)
    if not data or "playlistId" not in (data.get("album") or {}):
        try:
            data = fetch_album(bid)
        except HTTPException:
            raise
        except Exception as exc:
            raise api_error(exc)
        write_cache(bid, data)
    plid = data["album"].get("playlistId")
    if not plid:
        raise HTTPException(400, "YouTube Music doesn't let this album be added to the library from here.")
    try:
        with _yt_lock:
            get_yt().rate_playlist(plid, "LIKE" if body.favorite else "INDIFFERENT")
    except HTTPException:
        raise
    except Exception as exc:
        print(f"album favorite failed ({bid}): {exc.__class__.__name__}: {str(exc)[:300]}")
        raise api_error(exc, account_level=True)
    saved = read_cache("_albums")
    if saved is not None:
        albums = [x for x in saved.get("albums") or [] if x.get("id") != bid]
        if body.favorite:
            albums.insert(0, album_entry(bid, data))
        saved["albums"] = albums
        write_cache("_albums", saved)
    return {"ok": True, "favorite": body.favorite}


def podcast_entry(pid: str, data: dict) -> dict:
    pod = data.get("podcast") or {}
    return {"id": pid, "title": data.get("title") or "", "author": pod.get("author") or "", "art": pod.get("cover")}


def _find_key(o, key: str):
    """The first value stored under key anywhere in o (depth first)."""
    if isinstance(o, dict):
        if key in o:
            return o[key]
        o = list(o.values())
    if isinstance(o, list):
        for v in o:
            found = _find_key(v, key)
            if found is not None:
                return found
    return None


def parse_library_podcast(data: dict) -> dict:
    """One podcast in your library. ytmusicapi's own parser crashes on a podcast YouTube no longer has
    ("This podcast is unavailable": its title has no link), which broke the whole list. This one keeps it, marked."""
    runs = (data.get("title") or {}).get("runs") or [{}]
    nav_ = data.get("navigationEndpoint") or {}
    bid = (_find_key(runs[0].get("navigationEndpoint") or {}, "browseId")
           or (nav_.get("browseEndpoint") or {}).get("browseId") or "")
    target = _find_key(data.get("menu") or {}, "target") or _find_key(nav_, "target") or {}
    plid = target.get("playlistId") if isinstance(target, dict) else None
    if not bid and plid:
        bid = "MPSP" + plid
    sub = ((data.get("subtitle") or {}).get("runs") or [{}])[0]
    thumbs = _find_key(data.get("thumbnailRenderer") or {}, "thumbnails") or []
    return {"browseId": bid, "title": runs[0].get("text") or "", "author": sub.get("text") or "",
            "thumbnails": thumbs, "unavailable": "addToToastAction" in nav_}


def get_library_podcasts_raw(yt) -> list:
    from ytmusicapi.continuations import get_continuations
    from ytmusicapi.navigation import GRID
    from ytmusicapi.parsers.browsing import parse_content_list
    from ytmusicapi.parsers.library import get_library_contents
    from ytmusicapi.mixins._utils import prepare_order_params
    body = {"browseId": "FEmusic_library_non_music_audio_list", "params": prepare_order_params("recently_added")}
    results = get_library_contents(yt._send_request("browse", body), GRID)
    if results is None:
        return []
    parse = lambda contents: parse_content_list(contents, parse_library_podcast)
    items = parse(results["items"])
    if "continuations" in results:
        items += get_continuations(results, "gridContinuation", None, lambda extra: yt._send_request("browse", body, extra), parse)
    return items


@app.get("/api/podcasts")
def library_podcasts(refresh: int = 0):
    """The podcasts in your YouTube Music library, after New episodes and Episodes for later."""
    if not refresh:
        cached = read_cache("_podcasts")
        if cached:
            return {**cached, "cached": True}
    try:
        with _yt_lock:
            items = get_library_podcasts_raw(get_yt())
    except HTTPException:
        raise
    except Exception as exc:
        print(f"library podcasts failed: {exc.__class__.__name__}: {str(exc)[:300]}")
        raise api_error(exc, account_level=True)
    out = [{"id": pid, "title": title, "author": "", "art": None, "list": True} for pid, title in EPISODE_LISTS.items()]
    seen = set()
    for it in items:
        bid = it.get("browseId") or ""
        if not bid.startswith("MPSP") or bid in seen:   # skips "Add podcast" and New episodes (VLRDPN), which is already first
            continue
        seen.add(bid)
        thumbs = it.get("thumbnails") or []
        out.append({"id": bid, "title": it.get("title") or "", "author": it.get("author") or "",
                    "art": thumbs[-1]["url"] if thumbs else None, **({"unavailable": True} if it.get("unavailable") else {})})
    data = {"podcasts": out, "fetched": int(time.time())}
    write_cache("_podcasts", data)
    return {**data, "cached": False}


class SubBody(BaseModel):
    id: str
    subscribe: bool


@app.post("/api/podcastsub")
def subscribe_podcast(body: SubBody):
    """Adds the podcast to your YouTube Music library (or takes it out). Its new episodes then show in New episodes."""
    pid = safe_id(body.id)
    if not is_podcast(pid):
        raise HTTPException(400, "Not a podcast.")
    try:
        with _yt_lock:
            get_yt().rate_playlist(pid.removeprefix("MPSP"), "LIKE" if body.subscribe else "INDIFFERENT")
    except HTTPException:
        raise
    except Exception as exc:
        print(f"podcast subscribe failed ({pid}): {exc.__class__.__name__}: {str(exc)[:300]}")
        raise api_error(exc, account_level=True)
    data = read_cache(pid)
    if data and data.get("podcast"):
        data["podcast"]["saved"] = body.subscribe
        write_cache(pid, data)
    saved = read_cache("_podcasts")
    if saved is not None:
        pods = [x for x in saved.get("podcasts") or [] if x.get("id") != pid]
        if body.subscribe and data:
            at = sum(1 for x in pods if x.get("list"))   # after New episodes and Episodes for later
            pods.insert(at, podcast_entry(pid, data))
        saved["podcasts"] = pods
        write_cache("_podcasts", saved)
    return {"ok": True, "subscribed": body.subscribe}


_artist_lists: dict[str, list] = {}


@app.get("/api/artists/{video_id}")
def artists_of(video_id: str):
    """The artists of a song with their page ids, for songs saved before the player remembered them."""
    safe_id(video_id)
    if video_id in _artist_lists:
        return {"artists": _artist_lists[video_id]}
    try:
        with _yt_lock:
            wp = get_yt().get_watch_playlist(videoId=video_id, limit=1)
    except HTTPException:
        raise
    except Exception as exc:
        print(f"artist lookup failed ({video_id}): {exc.__class__.__name__}: {str(exc)[:300]}")
        raise api_error(exc)
    first = (wp.get("tracks") or [{}])[0]
    lst = [x for x in artist_list(first.get("artists")) if x.get("id")]
    if not lst:
        raise HTTPException(404, "YouTube Music doesn't have an artist page for this song.")
    _artist_lists[video_id] = lst
    return {"artists": lst}


_album_ids: dict[str, str] = {}


@app.get("/api/albumid/{video_id}")
def album_id(video_id: str):
    """The album a song belongs to, for songs saved before albums were remembered."""
    safe_id(video_id)
    if video_id in _album_ids:
        return {"id": _album_ids[video_id]}
    try:
        with _yt_lock:
            wp = get_yt().get_watch_playlist(videoId=video_id, limit=1)
    except HTTPException:
        raise
    except Exception as exc:
        print(f"album lookup failed ({video_id}): {exc.__class__.__name__}: {str(exc)[:300]}")
        raise api_error(exc)
    first = (wp.get("tracks") or [{}])[0]
    bid = (first.get("album") or {}).get("id")
    if not bid:
        raise HTTPException(404, "YouTube Music doesn't list an album for this song.")
    _album_ids[video_id] = bid
    return {"id": bid}


class LikeBody(BaseModel):
    id: str
    liked: bool
    track: dict | None = None   # what the page knows about the song, used to add it to the saved copy


def update_liked_cache(video_id: str, liked: bool, track: dict | None) -> None:
    """Keeps the saved copy of Liked songs in step with the like, so nothing has to be downloaded again."""
    data = read_cache("LM")
    if not data:
        return
    tracks = data.get("tracks") or []
    if liked:
        if any(t.get("id") == video_id for t in tracks):
            return
        t = track or {}
        tracks.insert(0, {
            "id": video_id,
            "title": str(t.get("title") or ""),
            "artists": str(t.get("artists") or ""),
            "artistList": t.get("artistList") if isinstance(t.get("artistList"), list) else [],
            "album": str(t.get("album") or ""),
            "albumId": t.get("albumId") if isinstance(t.get("albumId"), str) else None,
            "duration": t.get("duration") if isinstance(t.get("duration"), (int, float)) else 0,
            "art": t.get("art") if isinstance(t.get("art"), str) else None,
            "ok": True,
            "type": t.get("type") if isinstance(t.get("type"), str) else None,
        })
        if isinstance(data.get("count"), int):
            data["count"] += 1
    else:
        kept = [t for t in tracks if t.get("id") != video_id]
        if isinstance(data.get("count"), int):
            data["count"] = max(0, data["count"] - (len(tracks) - len(kept)))
        tracks = kept
    data["tracks"] = tracks
    write_cache("LM", data)


@app.post("/api/like")
def like(body: LikeBody):
    """Like or unlike a song. This is the same thumbs-up as in YouTube Music, so it shows up there too."""
    safe_id(body.id)
    try:
        with _yt_lock:
            get_yt().rate_song(body.id, "LIKE" if body.liked else "INDIFFERENT")
    except HTTPException:
        raise
    except Exception as exc:
        print(f"like failed ({body.id}): {exc.__class__.__name__}: {str(exc)[:300]}")
        raise api_error(exc, account_level=True)
    update_liked_cache(body.id, body.liked, body.track)
    return {"ok": True, "liked": body.liked}


class RemoveBody(BaseModel):
    playlist: str
    id: str | None = None
    sid: str | None = None
    pos: int | None = None   # 1-based position the page saw, to tell apart a song that is in the playlist twice


@app.post("/api/remove")
@serialized_edit
def remove(body: RemoveBody):
    """Removes one song from one of your playlists, in YouTube Music too."""
    pid = safe_id(body.playlist)
    if pid == "LM":
        raise HTTPException(400, "Liked songs are changed with the star, not removed like this.")
    snapshot(pid, "Remove song")
    vid, sid = body.id, body.sid
    if not vid or not sid:
        # The saved copy is older than this feature and has no entry ids: download the playlist again to get them.
        try:
            data = fetch_playlist(pid, None)
        except HTTPException:
            raise
        except Exception as exc:
            raise api_error(exc)
        write_cache(pid, data)
        tracks = data["tracks"]
        pick = None
        if body.pos and 1 <= body.pos <= len(tracks) and (not vid or tracks[body.pos - 1].get("id") == vid):
            pick = tracks[body.pos - 1]
        elif vid:
            pick = next((t for t in tracks if t.get("id") == vid), None)
        if not pick:
            raise HTTPException(404, "That song is no longer in the playlist. Sync it to refresh the list.")
        vid, sid = pick.get("id"), pick.get("sid")
    if not vid or not sid:
        raise HTTPException(400, "YouTube Music doesn't allow removing this one from here (an unavailable song, or "
                                 "a playlist that isn't yours). Remove it in YouTube Music.")
    try:
        with _yt_lock:
            result = get_yt().remove_playlist_items(pid, [{"videoId": vid, "setVideoId": sid}])
    except HTTPException:
        raise
    except Exception as exc:
        print(f"remove failed ({pid}, {vid}): {exc.__class__.__name__}: {str(exc)[:300]}")
        raise api_error(exc)
    if not (isinstance(result, str) and "SUCCEEDED" in result.upper()):
        print(f"remove refused ({pid}, {vid}): {str(result)[:300]}")
        raise HTTPException(502, "YouTube Music did not remove it: " + str(result)[:200])
    print(f"removed {vid} from {pid}")
    # keep the saved copy in step, so nothing has to be downloaded again
    data = read_cache(pid)
    if data:
        tracks = data.get("tracks") or []
        i = next((k for k, t in enumerate(tracks) if t.get("sid") == sid), None)
        if i is None and body.pos and 1 <= body.pos <= len(tracks) and tracks[body.pos - 1].get("id") == vid:
            i = body.pos - 1
        if i is not None:
            del tracks[i]
            if isinstance(data.get("count"), int):
                data["count"] = max(0, data["count"] - 1)
            write_cache(pid, data)
    return {"ok": True}


def track_entry(vid: str, t: dict, sid) -> dict:
    """A song as the saved copy of a playlist keeps it, from what the page knew about it."""
    return {
        "id": vid,
        "title": str(t.get("title") or ""),
        "artists": str(t.get("artists") or ""),
        "artistList": t.get("artistList") if isinstance(t.get("artistList"), list) else [],
        "album": str(t.get("album") or ""),
        "albumId": t.get("albumId") if isinstance(t.get("albumId"), str) else None,
        "duration": t.get("duration") if isinstance(t.get("duration"), (int, float)) else 0,
        "art": t.get("art") if isinstance(t.get("art"), str) else None,
        "ok": True,
        "type": t.get("type") if isinstance(t.get("type"), str) else None,
        "sid": sid,
    }


class AddBody(BaseModel):
    playlist: str
    id: str
    track: dict | None = None   # what the page knows about the song, for the saved copy


@app.post("/api/addtoplaylist")
@serialized_edit
def add_to_playlist(body: AddBody):
    """Adds a song to the end of one of your playlists, in YouTube Music too."""
    pid, vid = safe_id(body.playlist), safe_id(body.id)
    if pid == "LM" or is_album(pid) or is_podcast(pid) or is_episode_list(pid):
        raise HTTPException(400, "Songs can't be added to that.")
    snapshot(pid, "Add song")
    cached = read_cache(pid)
    if cached and any(t.get("id") == vid for t in cached.get("tracks") or []):
        raise HTTPException(409, "That song is already in the playlist.")
    try:
        with _yt_lock:
            result = get_yt().add_playlist_items(pid, [vid], duplicates=False)
    except HTTPException:
        raise
    except Exception as exc:
        print(f"add to playlist failed ({pid}, {vid}): {exc.__class__.__name__}: {str(exc)[:300]}")
        raise api_error(exc)
    if not (isinstance(result, dict) and "SUCCEEDED" in str(result.get("status", "")).upper()):
        print(f"add to playlist refused ({pid}, {vid}): {str(result)[:300]}")
        raise HTTPException(502, "YouTube Music did not add it. It may already be in the playlist, or the playlist isn't yours.")
    sid = next((r.get("setVideoId") for r in result.get("playlistEditResults") or [] if r), None)
    if cached:
        cached.setdefault("tracks", []).append(track_entry(vid, body.track or {}, sid))
        if isinstance(cached.get("count"), int):
            cached["count"] += 1
        write_cache(pid, cached)
    print(f"added {vid} to {pid}")
    return {"ok": True, "sid": sid}


def edit_listing(change) -> None:
    """Changes the saved list of playlists (the sidebar) without downloading it again."""
    data = read_cache("_playlists")
    if data and isinstance(data.get("playlists"), list):
        change(data["playlists"])
        write_cache("_playlists", data)


def own_playlist(pid: str) -> str:
    safe_id(pid)
    if pid == "LM" or is_album(pid) or is_artist(pid) or is_podcast(pid) or is_episode_list(pid):
        raise HTTPException(400, "That one can't be changed like this.")
    return pid


def succeeded(result) -> bool:
    return "SUCCEEDED" in str(result.get("status", "") if isinstance(result, dict) else result).upper()


class AddManyBody(BaseModel):
    playlist: str
    tracks: list[dict]


@app.post("/api/addmany")
@serialized_edit
def add_many(body: AddManyBody):
    """Adds several songs to the end of one of your playlists. Songs already in it are skipped."""
    pid = own_playlist(body.playlist)
    saved = snapshot(pid, "Add songs")
    cached = saved["playlist"]
    have = {t.get("id") for t in cached["tracks"]}
    picked = {}
    for t in body.tracks:
        vid = t.get("id")
        if isinstance(vid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", vid) and vid not in have:
            picked.setdefault(vid, t)
    added, sids, error = [], {}, None
    for ids in batches(list(picked)):
        try:
            with _yt_lock:
                result = get_yt().add_playlist_items(pid, ids, duplicates=False)
            if not isinstance(result, dict) or not succeeded(result):
                raise RuntimeError("YouTube Music did not confirm this batch. Sync before trying again.")
            results = result.get("playlistEditResults") or []
            for i, vid in enumerate(ids):
                r = results[i] if i < len(results) else {}
                sids[vid] = r.get("setVideoId") if isinstance(r, dict) else None
                cached["tracks"].append(track_entry(vid, picked[vid], sids[vid]))
            added.extend(ids)
            cached["count"] = len(cached["tracks"])
            write_cache(pid, cached)
        except Exception as exc:
            error = str(exc)[:250]
            break
    return {"added": len(added), "addedIds": added, "sids": sids,
            "skipped": len(body.tracks) - len(picked), "failed": len(picked) - len(added),
            "error": error, "backup": saved["key"]}


class RemoveManyBody(BaseModel):
    playlist: str
    items: list[dict]   # {id, sid, pos} for each song


@app.post("/api/removemany")
@serialized_edit
def remove_many(body: RemoveManyBody):
    """Removes several songs from one of your playlists, in YouTube Music too."""
    pid = own_playlist(body.playlist)
    saved = snapshot(pid, "Remove songs")
    data = saved["playlist"]
    tracks, used, send = data["tracks"], set(), []
    for item in body.items:
        sid, vid, pos = item.get("sid"), item.get("id"), item.get("pos")
        # An explicit entry id must still match. Never fall back to another copy.
        if sid:
            k = next((n for n, t in enumerate(tracks) if t.get("sid") == sid and (not vid or t.get("id") == vid)), None)
        elif isinstance(pos, int) and 1 <= pos <= len(tracks) and tracks[pos - 1].get("id") == vid:
            k = pos - 1
        else:
            k = None
        if k is not None and k not in used and tracks[k].get("sid") and tracks[k].get("id"):
            used.add(k)
            send.append({"videoId": tracks[k]["id"], "setVideoId": tracks[k]["sid"], "pos": pos})
    removed, error = [], None
    for batch in batches(send):
        try:
            with _yt_lock:
                result = get_yt().remove_playlist_items(pid, [{"videoId": t["videoId"], "setVideoId": t["setVideoId"]} for t in batch])
            if not succeeded(result):
                raise RuntimeError("YouTube Music did not confirm this batch. Sync before trying again.")
            removed.extend(batch)
            gone = {t["setVideoId"] for t in batch}
            data["tracks"] = [t for t in data["tracks"] if t.get("sid") not in gone]
            data["count"] = len(data["tracks"])
            write_cache(pid, data)
        except Exception as exc:
            error = str(exc)[:250]
            break
    return {"removed": len(removed), "removedItems": removed,
            "skipped": len(body.items) - len(send), "failed": len(send) - len(removed),
            "error": error, "backup": saved["key"]}


# ---------------------------------------------------------------- your own playlists: create, rename, delete

class CreateBody(BaseModel):
    title: str
    ids: list[str] = []


@app.post("/api/playlist/create")
@serialized_edit
def create_playlist(body: CreateBody):
    title = body.title.strip()[:150]
    if not title:
        raise HTTPException(400, "Give the playlist a name.")
    ids = [i for i in body.ids if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", i or "")]
    try:
        with _yt_lock:
            result = get_yt().create_playlist(title, "", privacy_status="PRIVATE", video_ids=ids[:100] or None)
    except HTTPException:
        raise
    except Exception as exc:
        print(f"create playlist failed: {exc.__class__.__name__}: {str(exc)[:300]}")
        raise api_error(exc)
    if not isinstance(result, str) or not re.fullmatch(r"[A-Za-z0-9_-]{5,80}", result):
        print(f"create playlist refused: {str(result)[:300]}")
        raise HTTPException(502, "YouTube Music did not create the playlist: " + str(result)[:200])
    confirmed = min(100, len(ids))
    warning = None
    for batch in batches(ids[100:]):
        try:
            with _yt_lock:
                added = get_yt().add_playlist_items(result, batch, duplicates=True)
            if not succeeded(added):
                raise RuntimeError("YouTube did not confirm the next batch")
            confirmed += len(batch)
        except Exception as exc:
            warning = f"Created with {confirmed} of {len(ids)} songs. Sync before retrying: {str(exc)[:150]}"
            break
    entry = {"id": result, "title": title, "count": str(confirmed), "warning": warning}
    edit_listing(lambda items: items.insert(min(1, len(items)), entry))
    print(f"created playlist {result} with {len(ids)} songs")
    return entry


class RenameBody(BaseModel):
    playlist: str
    title: str


@app.post("/api/playlist/rename")
@serialized_edit
def rename_playlist(body: RenameBody):
    pid, title = own_playlist(body.playlist), body.title.strip()[:150]
    if not title:
        raise HTTPException(400, "Give the playlist a name.")
    snapshot(pid, "Rename playlist")
    try:
        with _yt_lock:
            result = get_yt().edit_playlist(pid, title=title)
    except HTTPException:
        raise
    except Exception as exc:
        print(f"rename failed ({pid}): {exc.__class__.__name__}: {str(exc)[:300]}")
        raise api_error(exc)
    if not succeeded(result):
        raise HTTPException(502, "YouTube Music did not rename it. The playlist may not be yours.")
    def retitle(items):
        for p in items:
            if p.get("id") == pid:
                p["title"] = title
    edit_listing(retitle)
    data = read_cache(pid)
    if data:
        data["title"] = title
        write_cache(pid, data)
    return {"ok": True, "title": title}


class DeleteBody(BaseModel):
    playlist: str
    confirmation: str = ""


@app.post("/api/playlist/delete")
@serialized_edit
def delete_playlist(body: DeleteBody):
    if body.confirmation.strip().lower() != "yes":
        raise HTTPException(400, "Type yes to confirm playlist deletion.")
    pid = own_playlist(body.playlist)
    saved = snapshot(pid, "Delete playlist")
    reported = saved["playlist"].get("count")
    captured = len(saved["playlist"]["tracks"])
    if isinstance(reported, int) and reported > captured:
        raise HTTPException(409, f"Nothing was deleted. YouTube reports {reported} entries but returned only {captured} for the backup. The snapshot is saved; use YouTube Music to check the missing entries first.")
    try:
        with _yt_lock:
            result = get_yt().delete_playlist(pid)
    except HTTPException:
        raise
    except Exception as exc:
        print(f"delete failed ({pid}): {exc.__class__.__name__}: {str(exc)[:300]}")
        raise api_error(exc)
    if not succeeded(result):
        raise HTTPException(502, "YouTube Music did not delete it. The playlist may not be yours.")
    edit_listing(lambda items: items.__setitem__(slice(None), [p for p in items if p.get("id") != pid]))
    cache_path(pid).unlink(missing_ok=True)
    print(f"deleted playlist {pid}")
    return {"ok": True}


# ---------------------------------------------------------------- backups and replacement songs

@app.get("/api/log")
def read_log(lines: int = 200):
    """The end of onion.log, for the "Show log" button. Colour codes from yt-dlp are removed."""
    path = BASE / "onion.log"
    if not path.exists():
        return {"text": "", "path": str(path)}
    with open(path, "rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 200_000))
        raw = f.read().decode("utf-8", "replace")
    text = re.sub(r"\x1b\[[0-9;]*m", "", raw)
    return {"text": "\n".join(text.splitlines()[-max(1, min(lines, 1000)):]), "path": str(path)}

@app.get("/api/backups")
def list_backups():
    return {"backups": backups.listing()}

@app.get("/api/backups/{key}")
def export_backup(key: str):
    from fastapi.responses import JSONResponse
    try:
        data = backups.read(key)
    except (ValueError, OSError):
        raise HTTPException(404, "Backup not found")
    return JSONResponse(data, headers={"Content-Disposition": f'attachment; filename="onion-backup-{key}.json"'})

class BackupBody(BaseModel):
    playlist: str

@app.post("/api/backup")
@serialized_edit
def manual_backup(body: BackupBody):
    data = snapshot(own_playlist(body.playlist), "Manual backup")
    return {"key": data["key"], "count": len(data["playlist"]["tracks"])}

class RestoreBody(BaseModel):
    key: str

@app.post("/api/restore")
@serialized_edit
def restore_backup(body: RestoreBody):
    try:
        data = backups.read(body.key)["playlist"]
    except (ValueError, OSError):
        raise HTTPException(404, "Backup not found")
    ids = [t["id"] for t in data["tracks"] if t.get("id")]
    result = create_playlist(CreateBody(title=data["title"] + " (recovered)", ids=ids))
    result["unavailable"] = len(data["tracks"]) - len(ids)
    result["notReturned"] = max(0, (data.get("count") or len(data["tracks"])) - len(data["tracks"]))
    return result

class ReplaceBody(BaseModel):
    playlist: str
    sid: str
    replacement: str

@app.post("/api/replace")
@serialized_edit
def replace_song(body: ReplaceBody):
    pid, vid = own_playlist(body.playlist), safe_id(body.replacement)
    saved = snapshot(pid, "Replace unavailable song")
    tracks = saved["playlist"]["tracks"]
    index = next((i for i, t in enumerate(tracks) if t.get("sid") == body.sid), None)
    if index is None:
        raise HTTPException(409, "The original entry changed. Sync the playlist first.")
    original = tracks[index]
    if not original.get("id"):
        raise HTTPException(400, "YouTube does not provide an id to remove this unavailable entry. Add the alternative using Add to playlist, then remove the old entry in YouTube Music.")
    try:
        with _yt_lock:
            yt = get_yt()
            result = yt.add_playlist_items(pid, [vid], duplicates=True)
            entries = result.get("playlistEditResults") or [] if isinstance(result, dict) else []
            sid = entries[0].get("setVideoId") if entries else None
            if not succeeded(result) or not sid:
                raise RuntimeError("Could not confirm the added alternative; original was kept. Sync before trying again.")
            if not succeeded(yt.edit_playlist(pid, moveItem=(sid, body.sid))):
                raise RuntimeError("Alternative was added at the end; original was kept because moving failed.")
            if not succeeded(yt.remove_playlist_items(pid, [{"videoId": original["id"], "setVideoId": body.sid}])):
                raise RuntimeError("Alternative was added; original was kept because removal failed.")
        write_cache(pid, fetch_playlist(pid, None))
    except Exception as exc:
        raise HTTPException(502, str(exc)[:300] + " A backup is available in Backups & recovery.")
    return {"ok": True, "backup": saved["key"]}

# ---------------------------------------------------------------- lyrics

_lyrics: dict[str, dict] = {}
_timed_lyrics = True   # tried first; switched off if YouTube refuses it


@app.get("/api/lyrics/{video_id}")
def lyrics(video_id: str):
    """Lyrics for a song, with timestamps when YouTube Music has them: {lines: [{t, text}]}, or {text}, or {}."""
    global _timed_lyrics
    safe_id(video_id)
    if video_id in _lyrics:
        return _lyrics[video_id]
    out: dict = {}
    try:
        with _yt_lock:
            browse = get_yt().get_watch_playlist(video_id, limit=1).get("lyrics")
            data = None
            if browse and _timed_lyrics:
                try:
                    data = get_yt().get_lyrics(browse, timestamps=True)
                except Exception:
                    _timed_lyrics = False   # YouTube refuses the timed kind for this login: plain lyrics only from now on
            if browse and not data:
                data = get_yt().get_lyrics(browse)
        if data and data.get("lyrics"):
            if data.get("hasTimestamps"):
                out = {"lines": [{"t": l.start_time, "text": l.text} for l in data["lyrics"]]}
            else:
                out = {"text": str(data["lyrics"])}
            out["source"] = str(data.get("source") or "")
    except HTTPException:
        raise
    except Exception as exc:
        print(f"lyrics failed ({video_id}): {exc.__class__.__name__}: {str(exc)[:200]}")
        return {}   # not cached, so a later try can work
    if len(_lyrics) > 200:
        _lyrics.clear()
    _lyrics[video_id] = out
    return out


_where_cache: dict[str, tuple[float, str, dict]] = {}   # playlist id -> (file time, title, {song id: first position})


@app.get("/api/where/{video_id}")
def where(video_id: str):
    """Which of the saved playlists contain this song, and at what position."""
    safe_id(video_id)
    listing = (read_cache("_playlists") or {}).get("playlists") or []
    found, searched = [], 0
    for p in listing:
        path = cache_path(p["id"])
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        hit = _where_cache.get(p["id"])
        if not hit or hit[0] != mtime:
            data = read_cache(p["id"])
            if not data:
                continue
            first: dict[str, int] = {}
            for i, t in enumerate(data.get("tracks") or [], 1):
                first.setdefault(t.get("id"), i)
            hit = (mtime, data.get("title") or p["title"], first)
            _where_cache[p["id"]] = hit
        searched += 1
        if video_id in hit[2]:
            found.append({"id": p["id"], "title": hit[1], "pos": hit[2][video_id]})
    return {"playlists": found, "searched": searched, "total": len(listing)}


# ---------------------------------------------------------------- audio side

_stream_cache: dict[str, tuple[float, dict]] = {}
_errors: dict[str, tuple[float, str]] = {}


def find_js_runtimes() -> dict:
    """yt-dlp needs Deno or Node. When started from a shortcut the PATH can be older than the install,
    so also look in the places they usually end up."""
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    extra = {
        "deno": [home / ".deno" / "bin" / "deno.exe", local / "Microsoft" / "WinGet" / "Links" / "deno.exe"],
        "node": [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "nodejs" / "node.exe"],
    }
    found = {}
    for name in ("deno", "node"):
        path = shutil.which(name) or next((str(p) for p in extra[name] if p.exists()), None)
        if path:
            found[name] = {"path": path}
    return found


JS_RUNTIMES = find_js_runtimes()


_rejected_manual_cookie_mtime = None

def selected_cookie_file():
    try:
        stamp = MANUAL_COOKIES.stat().st_mtime_ns
    except OSError:
        stamp = None
    if stamp is not None and not (stamp == _rejected_manual_cookie_mtime and AUTO_COOKIES.exists()):
        return MANUAL_COOKIES
    return AUTO_COOKIES if AUTO_COOKIES.exists() else None


def invalidate_stream(video_id, status=None):
    global _rejected_manual_cookie_mtime
    _stream_cache.pop(video_id, None)
    if status == 403 and selected_cookie_file() == MANUAL_COOKIES and AUTO_COOKIES.exists():
        _rejected_manual_cookie_mtime = MANUAL_COOKIES.stat().st_mtime_ns
        _stream_cache.clear()
        print("YouTube rejected audio from the manual cookies; retrying with Onion's automatic cookies.")


def ytdlp_options() -> dict:
    cfg = load_config()
    opts = {
        "format": cfg.get("audio_format", "bestaudio[ext=m4a]/bestaudio/best"),
        "quiet": True,
        "noplaylist": True,
        "skip_download": True,
        # YouTube needs a small JavaScript engine to unlock audio streams. Use Deno, or Node if that's what you have.
        "js_runtimes": JS_RUNTIMES or {"deno": {}, "node": {}},
    }
    if cfg.get("player_client"):
        # optional experiment, e.g. "player_client": ["tv", "web_safari"] in config.json
        pc = cfg["player_client"]
        opts["extractor_args"] = {"youtube": {"player_client": pc if isinstance(pc, list) else [pc]}}
    cookie_file = selected_cookie_file()
    if cookie_file == MANUAL_COOKIES or _rejected_manual_cookie_mtime is not None and cookie_file == AUTO_COOKIES:
        opts["cookiefile"] = str(cookie_file)
    elif cfg.get("cookies_from_browser"):
        opts["cookiesfrombrowser"] = (cfg["cookies_from_browser"],)
    elif cookie_file:
        opts["cookiefile"] = str(cookie_file)
    return opts


# yt-dlp sessions are kept and reused. Starting a fresh one for every song re-reads the cookies and
# re-solves YouTube's player script each time, which is most of the wait. A new login or changed
# settings make them start fresh. Two sessions run side by side, so two songs can be looked up at once.
SLOTS = 2
_slots: "queue.Queue[dict]" = queue.Queue()
for _ in range(SLOTS):
    _slots.put({"ydl": None, "key": None})
_id_locks: dict[str, threading.Lock] = {}
_id_guard = threading.Lock()


def slot_ydl(slot: dict):
    key = []
    for f in (MANUAL_COOKIES, AUTO_COOKIES, CONFIG_FILE):
        try:
            key.append(f.stat().st_mtime)
        except OSError:
            key.append(None)
    key.append(str(selected_cookie_file()))
    if slot["ydl"] is None or key != slot["key"]:
        if slot["ydl"] is not None:
            try:
                # Imported cookie files are user snapshots; do not overwrite
                # them when retiring a resolver session.
                slot["ydl"].params["cookiefile"] = None
                slot["ydl"].close()
            except Exception:
                pass
        slot["ydl"] = yt_dlp.YoutubeDL(ytdlp_options())
        slot["key"] = key
    return slot["ydl"]


def _fresh(video_id: str):
    hit = _stream_cache.get(video_id)
    return hit[1] if hit and hit[0] > time.time() else None


def resolve(video_id: str) -> dict:
    found = _fresh(video_id)
    if found:
        return found
    with _id_guard:
        id_lock = _id_locks.setdefault(video_id, threading.Lock())
    with id_lock:   # the same song is never looked up twice at once
        found = _fresh(video_id)
        if found:
            return found
        slot = _slots.get()
        started = time.time()
        try:
            info = slot_ydl(slot).extract_info(f"https://music.youtube.com/watch?v={video_id}", download=False)
            url = info.get("url") or (info.get("requested_formats") or [{}])[0].get("url")
            if not url:
                raise RuntimeError("yt-dlp found no audio stream")
        except Exception as exc:
            msg = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).replace("ERROR: ", "").strip()
            if "unavailable" not in msg.lower() and "not available" not in msg.lower():
                slot["ydl"] = None   # something odd: start a clean session next time
            _errors[video_id] = (time.time(), msg[:200])
            raise RuntimeError(msg[:200]) from exc
        finally:
            _slots.put(slot)
            with _id_guard:
                if len(_id_locks) > 500:
                    _id_locks.clear()
        stream = {"url": url, "headers": info.get("http_headers") or {}, "ext": info.get("ext") or ""}
        print(f"looked up {video_id} in {time.time() - started:.1f}s")
        _errors.pop(video_id, None)
        if len(_stream_cache) > 300:
            _stream_cache.clear()
        _stream_cache[video_id] = (time.time() + STREAM_TTL, stream)
        return stream


@app.get("/api/warm/{video_id}")
async def warm(video_id: str):
    """Resolve a stream ahead of time, so the next track starts instantly."""
    safe_id(video_id)
    try:
        await run_in_threadpool(resolve, video_id)
        return {"ok": True}
    except Exception:
        return {"ok": False}


@app.get("/api/lasterror/{video_id}")
def last_error(video_id: str):
    safe_id(video_id)
    hit = _errors.get(video_id)
    return {"error": hit[1] if hit and time.time() - hit[0] < 120 else None}


@app.get("/api/audio/{video_id}")
async def audio(video_id: str, request: Request):
    return await stream_audio(video_id, request)


async def stream_audio(video_id: str, request: Request):
    """Streams the audio through this server so seeking works and expired URLs are retried."""
    safe_id(video_id)
    for attempt in (1, 2):
        try:
            stream = await run_in_threadpool(resolve, video_id)
        except Exception as exc:
            raise HTTPException(502, str(exc))
        headers = {k: v for k, v in stream["headers"].items() if k.lower() != "accept-encoding"}
        headers["Accept-Encoding"] = "identity"
        if "range" in request.headers:
            headers["Range"] = request.headers["range"]
        client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(15, read=60))
        try:
            upstream = await client.send(client.build_request("GET", stream["url"], headers=headers), stream=True)
        except httpx.HTTPError as exc:
            await client.aclose()
            _stream_cache.pop(video_id, None)
            if attempt == 2:
                raise HTTPException(502, f"Could not reach YouTube: {exc.__class__.__name__}")
            continue
        if upstream.status_code in (403, 404, 410) and attempt == 1:
            await upstream.aclose()
            await client.aclose()
            invalidate_stream(video_id, upstream.status_code)   # stale URL or rejected manual cookies
            continue
        if upstream.status_code >= 400:
            await upstream.aclose()
            await client.aclose()
            raise HTTPException(502, f"YouTube answered {upstream.status_code}")
        keep = {k: v for k, v in upstream.headers.items()
                if k.lower() in ("content-type", "content-length", "content-range", "accept-ranges")}

        async def body(up=upstream, cl=client):
            try:
                async for chunk in up.aiter_raw(65536):
                    yield chunk
            finally:
                await up.aclose()
                await cl.aclose()

        return StreamingResponse(body(), status_code=upstream.status_code, headers=keep)


# ---------------------------------------------------------------- Sonos
# The speaker fetches the audio itself, so it needs an address on the network. The main server stays on 127.0.0.1
# (it holds your login and can edit your playlists); a second server, started only when you first use Sonos,
# listens on the network and offers nothing but the audio, under a secret part of the URL.

import sonos_cast
from sonos_audio import AudioCache, MIME

_sonos_audio = AudioCache(CACHE_DIR / "sonos-audio")

def prepare_sonos_audio(video_id):
    safe_id(video_id)
    return _sonos_audio.prepare(video_id, resolve, invalidate_stream)

CAST_PORT = int(os.environ.get("ONION_CAST_PORT", str(PORT + 1)))
cast_app = FastAPI(title="Onion Player audio for Sonos", docs_url=None, redoc_url=None, openapi_url=None)
_cast_started = threading.Lock()
_cast_running = False


@cast_app.api_route("/cast/{token}/{name}", methods=["GET", "HEAD"])
async def cast_audio(token: str, name: str, request: Request):
    if not secrets.compare_digest(token, sonos_cast.TOKEN):
        raise HTTPException(404)
    video_id = safe_id(name.rsplit(".", 1)[0])
    try:
        path = await run_in_threadpool(prepare_sonos_audio, video_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    except Exception as exc:
        raise HTTPException(502, str(exc))
    # FileResponse provides identical metadata for GET/HEAD and proper 206/416
    # byte-range responses. Only complete downloads are visible here.
    return FileResponse(path, media_type=MIME[path.suffix[1:]])


def start_cast_server() -> None:
    global _cast_running
    with _cast_started:
        if _cast_running:
            return
        import uvicorn
        server = uvicorn.Server(uvicorn.Config(cast_app, host="0.0.0.0", port=CAST_PORT, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        deadline = time.monotonic() + 5
        while not server.started:
            if server.should_exit or time.monotonic() >= deadline:
                server.should_exit = True
                raise RuntimeError(f"Sonos audio server could not start on port {CAST_PORT}")
            time.sleep(0.05)
        _cast_running = True
        print(f"Sonos audio is served on port {CAST_PORT}. If Windows asks about the firewall, allow private networks.")


def sonos_call(fn, *args):
    try:
        return fn(*args)
    except ImportError:
        raise HTTPException(500, "Sonos needs the soco package: run run.bat again to install it.")
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except Exception as exc:
        print(f"Sonos command {getattr(fn, '__name__', 'unknown')} failed: {type(exc).__name__}: {str(exc)[:200]}")
        raise HTTPException(502, f"Sonos: {str(exc)[:200]}")


class SonosPlay(BaseModel):
    ip: str
    id: str
    title: str = ""
    position: float = 0


class SonosCmd(BaseModel):
    ip: str
    cmd: str
    value: float | None = None


@app.get("/api/sonos/speakers")
async def sonos_speakers(refresh: bool = False):
    return {"speakers": await run_in_threadpool(sonos_call, sonos_cast.discover, refresh)}


@app.post("/api/sonos/play")
async def sonos_play(req: SonosPlay):
    safe_id(req.id)
    try:
        path = await run_in_threadpool(prepare_sonos_audio, req.id)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    except Exception as exc:
        raise HTTPException(502, str(exc))
    ext = path.suffix[1:]
    await run_in_threadpool(start_cast_server)
    def go():
        host = sonos_cast.lan_ip_for(req.ip)
        sonos_cast.play(req.ip, f"http://{host}:{CAST_PORT}{sonos_cast.cast_path(req.id, ext)}", req.title, req.position)
    await run_in_threadpool(sonos_call, go)
    return {"ok": True}


@app.post("/api/sonos/cmd")
async def sonos_cmd(req: SonosCmd):
    await run_in_threadpool(sonos_call, sonos_cast.command, req.ip, req.cmd, req.value)
    return {"ok": True}


class SonosGroup(BaseModel):
    ips: list[str]
    removed: list[str] = []


@app.post("/api/sonos/group")
async def sonos_group(req: SonosGroup):
    if not req.ips:
        raise HTTPException(400, "Pick at least one speaker")
    await run_in_threadpool(sonos_call, sonos_cast.set_group, req.ips, req.removed)
    return {"ok": True}


@app.get("/api/sonos/state")
async def sonos_state(ip: str, ips: str = ""):
    return await run_in_threadpool(sonos_call, sonos_cast.state, ip, [x for x in ips.split(",") if x])


# ---------------------------------------------------------------- the mini player window
# A second, small app window (static/mini.html). The main page pushes what is playing to the server, the mini window
# reads it from there and sends button presses back; the main page picks them up. Two browser profiles cannot talk
# to each other directly, which is why it goes through here.

_mini = {"state": {}, "cmds": [], "seen": -1e9, "close": False, "ready": False}   # ready: the window has answered since it was opened
MINI_FILE = BASE / "mini-window.json"
MINI_COMMANDS = {"play", "prev", "next", "mute", "seek", "volume"}


def find_browser() -> str | None:
    roots = [os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")]
    paths = [Path(r) / "Microsoft" / "Edge" / "Application" / "msedge.exe" for r in roots if r]
    paths += [Path(r) / "Google" / "Chrome" / "Application" / "chrome.exe" for r in roots if r]
    if os.environ.get("LOCALAPPDATA"):
        paths.append(Path(os.environ["LOCALAPPDATA"]) / "Google" / "Chrome" / "Application" / "chrome.exe")
    return next((str(p) for p in paths if p.is_file()), None)


def mini_alive() -> bool:
    return time.monotonic() - _mini["seen"] < 2.5


@app.get("/api/mini/alive")
async def mini_is_open():
    return {"open": mini_alive()}


@app.post("/api/mini/open")
async def mini_open():
    if mini_alive():
        return {"ok": True, "already": True}
    browser = find_browser()
    if not browser:
        raise HTTPException(500, "Edge or Chrome was not found, so the mini player can't open.")
    args = [browser, f"--app=http://127.0.0.1:{PORT}/mini.html", f"--user-data-dir={BASE / 'browser-profile-mini'}",
            "--no-first-run", "--no-default-browser-check"]
    size = "380,230"
    try:
        pos = json.loads(MINI_FILE.read_text("utf-8"))
        if isinstance(pos.get("x"), int) and isinstance(pos.get("y"), int):
            args.append(f"--window-position={pos['x']},{pos['y']}")
        if isinstance(pos.get("w"), int) and isinstance(pos.get("h"), int) and 250 <= pos["w"] <= 3000 and 150 <= pos["h"] <= 3000:
            size = f"{pos['w']},{pos['h']}"
    except (OSError, ValueError):
        pass
    args.append(f"--window-size={size}")
    try:
        subprocess.Popen(args, close_fds=True)
    except OSError as exc:
        raise HTTPException(500, f"Couldn't start the mini player: {exc}")
    _mini["cmds"].clear()
    _mini["close"] = False
    _mini["ready"] = False
    return {"ok": True}


@app.post("/api/mini/push")
async def mini_push(request: Request):
    """The main page says what is playing."""
    body = await request.json()
    if isinstance(body, dict):
        _mini["state"] = {k: body[k] for k in ("title", "artist", "art", "playing", "muted", "vol", "pos", "dur", "at") if k in body}
    return {"open": mini_alive()}


@app.get("/api/mini/state")
async def mini_state():
    """The mini window asks what to show. It also counts as a sign of life."""
    _mini["seen"] = time.monotonic()
    _mini["ready"] = True
    close, _mini["close"] = _mini["close"], False
    # No main page for a few seconds (a reload is back sooner): the mini window has nothing to steer, so it closes too.
    main_gone = _seen_ping and not _pages and _empty_since is not None and time.monotonic() - _empty_since > 3
    return {"state": _mini["state"], "close": close, "mainGone": bool(main_gone)}


class MiniCmd(BaseModel):
    cmd: str
    value: float | None = None


@app.post("/api/mini/cmd")
async def mini_cmd(body: MiniCmd):
    if body.cmd not in MINI_COMMANDS:
        raise HTTPException(400, "Unknown command")
    if len(_mini["cmds"]) < 20:
        _mini["cmds"].append({"cmd": body.cmd, "value": body.value})
    return {"ok": True}


@app.get("/api/mini/commands")
async def mini_commands(wait: int = 20):
    """The main page waits here for button presses from the mini window."""
    end = time.monotonic() + max(0, min(wait, 25))
    while not _mini["cmds"] and time.monotonic() < end:
        if _mini["ready"] and not mini_alive():
            break   # the window came up and is now gone: tell the page at once, even if this wait started before it opened
        await asyncio.sleep(0.25)
    cmds, _mini["cmds"] = _mini["cmds"], []
    return {"cmds": cmds, "open": mini_alive(), "ready": _mini["ready"]}


@app.post("/api/mini/close")
async def mini_close():
    was_open = mini_alive()
    if was_open:   # a flag left over for a window that is not there would close the next one the moment it opens
        _mini["close"] = True
    return {"ok": True, "wasOpen": was_open}


@app.post("/api/mini/gone")
async def mini_gone():
    """The mini window says goodbye (its X, or Alt+F4)."""
    _mini["seen"] = -1e9
    _mini["close"] = False
    return {"ok": True}


class MiniPos(BaseModel):
    x: int
    y: int
    w: int | None = None
    h: int | None = None


@app.get("/api/miniwindow")
def mini_window_saved():
    try:
        return json.loads(MINI_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


@app.post("/api/miniwindow")
def mini_window(body: MiniPos):
    if -10000 <= body.x <= 20000 and -10000 <= body.y <= 20000:
        data = {"x": body.x, "y": body.y}
        if body.w and body.h and 250 <= body.w <= 3000 and 150 <= body.h <= 3000:
            data.update(w=body.w, h=body.h)
        try:
            MINI_FILE.write_text(json.dumps(data), "utf-8")
        except OSError:
            pass
    return {"ok": True}


# ---------------------------------------------------------------- remember the app window's size and position

WINDOW_FILE = BASE / "window.json"   # read by "Onion Player.vbs" when it opens the window


class WindowBody(BaseModel):
    x: int
    y: int
    w: int
    h: int
    maximized: bool = False


@app.post("/api/window")
def save_window(body: WindowBody):
    if not (300 <= body.w <= 10000 and 300 <= body.h <= 10000 and -10000 <= body.x <= 20000 and -10000 <= body.y <= 20000):
        raise HTTPException(400, "Odd window size")
    data = {"x": body.x, "y": body.y, "w": body.w, "h": body.h, "max": False}
    if body.maximized:   # keep the size it had before, so un-maximizing later still goes back to it
        try:
            old = json.loads(WINDOW_FILE.read_text("utf-8"))
            data = {**{k: old[k] for k in ("x", "y", "w", "h") if isinstance(old.get(k), int)}, "max": True}
        except (OSError, ValueError):
            data = {"max": True}
    try:
        WINDOW_FILE.write_text(json.dumps(data), "utf-8")
    except OSError:
        pass
    return {"ok": True}


# ---------------------------------------------------------------- stop when the window is closed

AUTO_QUIT = bool(os.environ.get("ONION_AUTOQUIT"))   # set by "Onion Player.vbs", not by run.bat
QUIT_AFTER = 180    # seconds without a sign of life from a page that never said goodbye (a crash, or the computer slept)
CLOSE_GRACE = 8     # seconds after the last page said goodbye: long enough for a reload to come back
_pages: dict[str, float] = {}   # open pages and when each last pinged
_empty_since = time.monotonic()
_seen_ping = False


@app.get("/api/ping")
def ping(p: str = ""):
    global _seen_ping, _empty_since
    _pages[p[:40] or "-"] = time.monotonic()
    _seen_ping = True
    _empty_since = None
    return {"ok": True}


@app.post("/api/closing")
def closing(p: str = ""):
    """The page is going away (window closed, or reloading: then it pings again at once)."""
    global _empty_since
    _pages.pop(p[:40] or "-", None)
    if not _pages:
        _empty_since = time.monotonic()
    return {"ok": True}


def watch_for_close() -> None:
    global _empty_since
    last_tick = time.monotonic()
    while True:
        time.sleep(3)
        now = time.monotonic()
        if now - last_tick > 30:   # the computer was asleep: give the pages time to wake up and ping again
            for k in _pages:
                _pages[k] = now
            if _empty_since is not None:
                _empty_since = now
        last_tick = now
        for k, seen in list(_pages.items()):
            if now - seen > QUIT_AFTER:
                del _pages[k]
        if _pages:
            _empty_since = None
            continue
        if _empty_since is None:
            _empty_since = now
        limit = CLOSE_GRACE if _seen_ping else 600   # never opened at all: give up after 10 minutes
        if now - _empty_since > limit:
            print("The window was closed, stopping.")
            sonos_cast.stop_all()
            os._exit(0)


# Registered last, so the /api routes above win.
class FreshStaticFiles(StaticFiles):
    """The browser asks again before reusing a page, script or style, so an update shows up after a restart."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/", FreshStaticFiles(directory=BASE / "static", html=True), name="static")


if __name__ == "__main__":
    import webbrowser

    import uvicorn

    import socket
    with socket.socket() as probe:
        probe.settimeout(0.5)
        if probe.connect_ex(("127.0.0.1", PORT)) == 0:
            print(f"Onion Player is already running at http://127.0.0.1:{PORT}")
            print("(probably hidden in the background, started from Onion Player.vbs). Opening it now.")
            print('To stop it, double-click "Stop Onion Player.bat".')
            if not os.environ.get("ONION_NO_BROWSER"):
                webbrowser.open(f"http://127.0.0.1:{PORT}")
            sys.exit(0)

    if not os.environ.get("ONION_NO_BROWSER"):
        threading.Timer(1.5, lambda: webbrowser.open(f"http://127.0.0.1:{PORT}")).start()
    if AUTO_QUIT:
        threading.Thread(target=watch_for_close, daemon=True).start()
    if JS_RUNTIMES:
        print("JavaScript runtime for yt-dlp: " + ", ".join(f"{k} ({v['path']})" for k, v in JS_RUNTIMES.items()))
    else:
        print("WARNING: no JavaScript runtime found, so songs will not play.")
        print("Install Deno with:  winget install DenoLand.Deno   then close this window and run.bat again.")
    print(f"Onion Player is running at http://127.0.0.1:{PORT}  (close this window to stop it)")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
