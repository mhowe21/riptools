"""riptools identify - work out which TV episode each title in a folder of disc rips is,
then rename them after you confirm.

How: ffmpeg grabs frames from the opening minutes of each title (where most shows put the
title card and credits) and Claude matches them against the show's episode list: from TMDb
(the source Jellyfin uses) when a TMDb API key is set, otherwise from TVMaze (free, no
account). Duplicates (same video, other audio) and short extras are detected locally with
ffprobe/ffmpeg.

Files written next to the rips:
  riptools/identify.json   cached results, so reruns don't ask Claude again
  riptools/renames.tsv     every rename, used by --undo
  extras/                  duplicates and extras are moved here

The TMDb key is read from $TMDB_API_KEY or ~/.config/riptools/config.json (see --set-tmdb-key).
"""

import argparse
import concurrent.futures as cf
import difflib
import getpass
import html
import json
import locale
import os
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from .claude import (LOCAL_URL, UsageLimitError, ask_claude, ask_local, extract_json, image_block,
                     pick_local_model)

SIDE_DIR = "riptools"
EXTRAS_DIR = "extras"
CACHE_NAME = "identify.json"
LOG_NAME = "renames.tsv"
TVMAZE = "https://api.tvmaze.com"
TMDB = "https://api.themoviedb.org/3"
TMDB_BATCH = 20       # seasons per request (TMDb's append_to_response limit)
SOURCE_NAMES = {"tmdb": "TMDb", "tvmaze": "TVMaze"}
USER_AGENT = "riptools/0.1"
WINDOW = 240          # seconds of the opening to sample
FRAME_EVERY = 4       # one frame every N seconds
TILE = (6, 5)         # frames per contact sheet (cols x rows)
TILE_WIDTH = 256
SUMMARY_LIMIT = 120   # include plot summaries only when there are at most this many candidates
SUMMARY_CHARS = 220
RETRIES = 2
NAMED_RE = re.compile(r" - S\d{2,}E\d{2,} - ")

SYSTEM_PROMPT = """You identify which episode of a TV series a video file from a disc rip is.

You get: the show name, a list of candidate episodes (season, number, title, sometimes a short summary), contact sheets of frames from the first minutes of the video (read left to right, top to bottom; the first sheet comes first in time), and sometimes the first subtitle lines.

How to decide:
- Most shows put the episode title on screen near the start (a title card) and/or writer and director credits. If you can read an episode title, match it to the list; small differences in punctuation, case or "Part 2" vs "Part II" are fine.
- Otherwise use what happens on screen (characters, villains, places, events) and any subtitle text, compared with the summaries.
- A recap ("previously on") at the start shows an EARLIER episode; the title card that follows names this one.
- If the video is not an episode (a menu, trailer, featurette or blank), set season and episode to null.

Confidence:
- "high": you read an episode title that clearly matches one candidate.
- "medium": no readable title, but credits or plot details strongly point to one candidate.
- "low": a guess.

Reply with ONLY a JSON object, no markdown:
{"season": <int or null>, "episode": <int or null>, "title_seen": <on-screen episode title exactly as shown, or null>, "confidence": "high"|"medium"|"low", "evidence": "<one short sentence>"}"""


# ---------- small helpers ----------

def save_terminal():
    """Remember the terminal's settings so prompts work even if a child process changed them."""
    try:
        import termios
        return termios.tcgetattr(sys.stdin.fileno()) if sys.stdin.isatty() else None
    except (ImportError, OSError, ValueError):   # Windows, or stdin is not a terminal
        return None


def restore_terminal(saved):
    if saved is None:
        return
    try:
        import termios
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, saved)
    except (ImportError, OSError, ValueError):
        pass


class AuthError(RuntimeError):
    pass


def http_json(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3:   # rate limit: wait and retry
                time.sleep(2 + attempt * 3)
                continue
            if e.code == 404:
                return None
            if e.code == 401:
                raise AuthError("TMDb rejected the API key; run: riptools identify --set-tmdb-key") from None
            raise


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, check=False, **kw)


def label_of(path):
    """Short label for a title: 't05' from MakeMKV names (..._t05.mkv), else the file stem."""
    m = re.search(r"_(t\d+)$", path.stem)
    return m.group(1) if m else path.stem


def fmt_time(sec):
    sec = int(round(sec or 0))
    return f"{sec // 60}:{sec % 60:02d}"


def safe_name(s):
    """Make text safe for exFAT / Windows / Jellyfin file names."""
    s = s.replace(":", " -").replace("/", "-").replace("\\", "-")
    s = s.replace('"', "'")
    s = re.sub(r'[?*<>|]', "", s)
    s = re.sub(r"[\x00-\x1f]", "", s)
    return re.sub(r"\s+", " ", s).strip().rstrip(" ")


def strip_html(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


# ---------- TMDb key ----------

def config_path():
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "riptools" / "config.json"


def load_config():
    try:
        return json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def tmdb_key():
    return (os.environ.get("TMDB_API_KEY") or load_config().get("tmdb_api_key") or "").strip() or None


def tmdb_get(path, key, **params):
    """GET from TMDb. A v4 Read Access Token (starts with eyJ) goes in a header, a v3 key in the URL."""
    headers = {"Accept": "application/json"}
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    else:
        params["api_key"] = key
    return http_json(f"{TMDB}{path}?{urllib.parse.urlencode(params)}", headers)


def set_tmdb_key():
    print("Paste your TMDb API key or Read Access Token (themoviedb.org > Settings > API).")
    print("It won't be shown as you type.")
    key = getpass.getpass("TMDb key: ").strip()
    if not key:
        sys.exit("nothing entered, nothing saved")
    try:
        tmdb_get("/configuration", key)
    except AuthError:
        sys.exit("TMDb rejected that key; nothing saved")
    except (urllib.error.URLError, OSError) as e:
        sys.exit(f"couldn't reach TMDb to check the key ({e}); nothing saved")
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    cfg = load_config()
    cfg["tmdb_api_key"] = key
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    print(f"Saved to {path}. identify now uses TMDb (Jellyfin's source) for episode lists.")


# ---------- show and episodes (TVMaze / TMDb) ----------

def guess_show(folder_name):
    s = re.sub(r"[™®©]", "", folder_name)
    s = re.sub(r"[_\-.]+", " ", s)
    for pat in (r"\bdis[ck]\s*\d+\b", r"\bd\d+\b", r"\bseason\s*\d+\b", r"\bs\d{1,2}\b",
                r"\bvol(ume)?\s*\d+\b", r"\bcomplete\b", r"\bbonus\b", r"\bblu\s*ray\b", r"\bdvd\b"):
        s = re.sub(pat, " ", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip()
    return s.title() if s.isupper() else s


def tvmaze_search(query):
    results = http_json(f"{TVMAZE}/search/shows?q={urllib.parse.quote(query)}") or []
    return [{"id": r["show"]["id"], "name": r["show"]["name"], "year": (r["show"].get("premiered") or "")[:4]}
            for r in results]


def tvmaze_load(show_id, specials=False):
    show = http_json(f"{TVMAZE}/shows/{show_id}?embed=episodes")
    if not show:
        raise RuntimeError(f"TVMaze has no show with id {show_id}")
    eps = [{"season": e["season"], "number": e["number"], "name": e["name"],
            "runtime": e.get("runtime"), "summary": strip_html(e.get("summary"))}
           for e in show["_embedded"]["episodes"] if e.get("number") is not None]
    year = (show.get("premiered") or "")[:4]
    return {"id": show["id"], "name": show["name"], "year": year, "source": "tvmaze"}, eps


def tmdb_search(query):
    data = tmdb_get("/search/tv", tmdb_key(), query=query) or {}
    return [{"id": r["id"], "name": r["name"], "year": (r.get("first_air_date") or "")[:4]}
            for r in data.get("results", [])]


def tmdb_load(show_id, specials=False):
    key = tmdb_key()
    show = tmdb_get(f"/tv/{show_id}", key)
    if not show:
        raise RuntimeError(f"TMDb has no show with id {show_id}")
    seasons = sorted(s["season_number"] for s in show.get("seasons", [])
                     if s.get("season_number") is not None and (specials or s["season_number"] > 0))
    eps = []
    for i in range(0, len(seasons), TMDB_BATCH):
        batch = seasons[i:i + TMDB_BATCH]
        data = tmdb_get(f"/tv/{show_id}", key,
                        append_to_response=",".join(f"season/{n}" for n in batch)) or {}
        for n in batch:
            for e in (data.get(f"season/{n}") or {}).get("episodes", []):
                if e.get("episode_number") is None:
                    continue
                eps.append({"season": e.get("season_number", n), "number": e["episode_number"],
                            "name": e.get("name") or f"Episode {e['episode_number']}",
                            "runtime": e.get("runtime"), "summary": (e.get("overview") or "").strip()})
    year = (show.get("first_air_date") or "")[:4]
    return {"id": show["id"], "name": show["name"], "year": year, "source": "tmdb"}, eps


SOURCES = {"tvmaze": (tvmaze_search, tvmaze_load), "tmdb": (tmdb_search, tmdb_load)}


def pick_source(choice):
    if choice == "tmdb" and not tmdb_key():
        sys.exit("error: --source tmdb needs a TMDb API key. Get a free one at themoviedb.org "
                 "(Settings > API), then run: riptools identify --set-tmdb-key")
    if choice == "auto":
        return "tmdb" if tmdb_key() else "tvmaze"
    return choice


def load_show(show, specials=False):
    return SOURCES[show.get("source", "tvmaze")][1](show["id"], specials)


def show_label(show):
    return f"{show['name']} ({show['year']})" if show.get("year") else show["name"]


def choose_show(args, folder, cache, source):
    cached = cache.get("show")
    if cached and cached.get("source", "tvmaze") == source and not args.show and not args.show_id:
        return cached
    search, load = SOURCES[source]
    if args.show_id:
        show, _ = load(args.show_id)
        return show
    query = args.show or guess_show(folder.name)
    shows = search(query)
    if not shows:
        sys.exit(f"error: {SOURCE_NAMES[source]} found no show for '{query}'. "
                 f"Pass --show \"Name\" or --show-id N.")
    top = shows[:5]
    print(f"Show search for '{query}':")
    for i, s in enumerate(top, 1):
        print(f"  {i}. {s['name']} ({s['year'] or '????'})  [{source} {s['id']}]")
    if args.yes or len(top) == 1:
        pick = 1
    else:
        ans = input("Use which show? [1] ").strip()
        if ans.lower() in ("q", "n"):
            sys.exit("stopped")
        pick = int(ans) if ans.isdigit() and 1 <= int(ans) <= len(top) else 1
    return {**top[pick - 1], "source": source}


# ---------- probing ----------

def probe(path):
    p = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
             str(path)], text=True)
    if p.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {p.stderr.strip()[-200:]}")
    d = json.loads(p.stdout)
    streams = d.get("streams", [])

    def kind(t):
        return [s for s in streams if s.get("codec_type") == t]
    audio = kind("audio")
    return {
        "duration": float(d.get("format", {}).get("duration") or 0),
        "audio": len(audio),
        "audio_langs": sorted({(s.get("tags") or {}).get("language", "und") for s in audio}),
        "subs": len(kind("subtitle")),
    }


def frame_md5(path, t):
    p = run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", str(path), "-map", "0:v:0",
             "-frames:v", "1", "-f", "md5", "-"], text=True)
    return p.stdout.strip()


def same_video(a, b, duration):
    return all(frame_md5(a, duration * f) == frame_md5(b, duration * f) for f in (0.25, 0.5, 0.75))


def find_duplicates_and_extras(titles):
    """Set t['status'] to 'duplicate'/'extra' (with t['note']) where it applies."""
    durations = [t["probe"]["duration"] for t in titles if t["probe"]["duration"] > 0]
    median = statistics.median(durations) if durations else 0
    for t in titles:
        d = t["probe"]["duration"]
        if median and d < 0.4 * median:
            t["status"], t["note"] = "extra", f"short ({fmt_time(d)}), likely an extra"
        elif median and d > 1.8 * median:
            t["note"] = f"long ({fmt_time(d)}), may be a 'play all' title"

    def rank(t):
        p = t["probe"]
        return (len(p["audio_langs"]), p["audio"], p["subs"], t["size"])

    pending = [t for t in titles if t.get("status") != "extra"]
    for i, a in enumerate(pending):
        for b in pending[i + 1:]:
            if a.get("status") == "duplicate" or b.get("status") == "duplicate":
                continue
            da, db = a["probe"]["duration"], b["probe"]["duration"]
            if abs(da - db) > 1.0:
                continue
            key = f"{b['name']}|{b['size']}"
            known = a.setdefault("same_as", {})
            if key not in known:
                known[key] = same_video(a["path"], b["path"], min(da, db))
            if known[key]:
                keep, dup = (a, b) if rank(a) >= rank(b) else (b, a)
                dup["status"] = "duplicate"
                dup["note"] = f"same video as {keep['label']} (other audio: commentary/alt mix?)"


# ---------- frames + model ----------

def contact_sheets(path, workdir, window=WINDOW):
    cols, rows = TILE
    sheets = max(1, round(window / FRAME_EVERY / (cols * rows)))
    out = Path(workdir) / f"{label_of(path)}_%d.jpg"
    p = run(["ffmpeg", "-v", "error", "-ss", "0", "-t", str(window), "-i", str(path), "-an", "-sn",
             "-vf", f"fps=1/{FRAME_EVERY},scale={TILE_WIDTH}:-2,tile={cols}x{rows}",
             "-frames:v", str(sheets), "-q:v", "4", "-y", str(out)], text=True)
    files = sorted(Path(workdir).glob(f"{label_of(path)}_*.jpg"), key=lambda f: int(f.stem.rsplit("_", 1)[1]))
    if not files:
        raise RuntimeError(f"ffmpeg made no frames: {p.stderr.strip()[-200:]}")
    return files


def srt_excerpt(path, lines=40):
    for cand in (path.with_suffix(".srt"), *sorted(path.parent.glob(path.stem + ".*.srt"))):
        if cand.exists():
            text = cand.read_text(encoding="utf-8-sig", errors="replace")
            dialog = [l for l in text.splitlines()
                      if l.strip() and not l.strip().isdigit() and "-->" not in l]
            return "\n".join(dialog[:lines])
    return None


def episode_list_text(eps):
    with_summary = len(eps) <= SUMMARY_LIMIT
    out = []
    for e in eps:
        line = f"S{e['season']:02d}E{e['number']:02d}  {e['name']}"
        if e.get("runtime"):
            line += f"  ({e['runtime']} min)"
        if with_summary and e.get("summary"):
            s = e["summary"]
            line += "  - " + (s[:SUMMARY_CHARS] + "…" if len(s) > SUMMARY_CHARS else s)
        out.append(line)
    return "\n".join(out)


def identify_title(t, show, eps_text, ask, workdir, window):
    sheets = contact_sheets(t["path"], workdir, window)
    text = [f"Show: {show_label(show)}",
            f"Video length: {fmt_time(t['probe']['duration'])}",
            f"Frames: one every {FRAME_EVERY} s from 0:00 to {fmt_time(window)}, {len(sheets)} sheet(s).",
            "", "Candidate episodes:", eps_text]
    excerpt = srt_excerpt(t["path"])
    if excerpt:
        text += ["", "First subtitle lines of this video:", excerpt]
    content = [image_block(f.read_bytes(), "image/jpeg") for f in sheets]
    content.append({"type": "text", "text": "\n".join(text)})
    last = None
    for _ in range(RETRIES + 1):
        try:
            ans = extract_json(ask(SYSTEM_PROMPT, content))
            break
        except UsageLimitError:
            raise
        except Exception as e:  # noqa: BLE001
            last = e
    else:
        raise RuntimeError(str(last))
    conf = str(ans.get("confidence", "low")).lower()
    return {
        "season": ans.get("season") if isinstance(ans.get("season"), int) else None,
        "episode": ans.get("episode") if isinstance(ans.get("episode"), int) else None,
        "title_seen": ans.get("title_seen"),
        "confidence": conf if conf in ("high", "medium", "low") else "low",
        "evidence": str(ans.get("evidence", ""))[:200],
    }


# ---------- proposal / table ----------

def episode_index(eps):
    return {(e["season"], e["number"]): e for e in eps}


ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6"}


def norm_title(s):
    """Comparable form of an episode title: case, punctuation, '&', 'Pt.'/'Part II' don't matter."""
    s = (s or "").lower().replace("&", " and ")
    s = re.sub(r"[^\w\s]", " ", s)
    words = []
    for w in s.split():
        if w in ("pt", "part"):
            w = "part"
        elif words and words[-1] == "part" and w in ROMAN:
            w = ROMAN[w]
        words.append(w)
    return "".join(words)


def match_title(seen, eps):
    """The episode whose title matches the title read on screen, or None if not exactly one."""
    if not seen:
        return None
    n = norm_title(seen)
    if not n:
        return None
    exact = [e for e in eps if norm_title(e["name"]) == n]
    if len(exact) == 1:
        return exact[0]
    if exact:
        return None   # same title in several seasons: let the model's number decide
    scored = sorted(((difflib.SequenceMatcher(None, n, norm_title(e["name"])).ratio(), i)
                     for i, e in enumerate(eps)), reverse=True)
    if scored and scored[0][0] >= 0.9 and (len(scored) == 1 or scored[1][0] < scored[0][0] - 0.05):
        return eps[scored[0][1]]
    return None


def build_proposals(titles, eps):
    idx = episode_index(eps)
    for t in titles:
        a = t.get("answer")
        t["pick"] = None
        if t.get("status") in ("duplicate", "extra"):
            t["action"] = "extra"
            continue
        if not a:
            t["action"] = "skip"
            continue
        key = (a["season"], a["episode"])
        seen = a.get("title_seen")
        by_title = match_title(seen, eps)
        if by_title:
            # A title read off the screen beats the model's episode number, which it can get wrong
            # in a long list even when it read the title correctly.
            tkey = (by_title["season"], by_title["number"])
            t["action"], t["pick"], t["conf"] = "rename", tkey, "high"
            if tkey != key:
                said = f"S{key[0]:02d}E{key[1]:02d}" if None not in key else "no episode"
                t["flag"] = (f"title card \"{seen}\" matches S{tkey[0]:02d}E{tkey[1]:02d} "
                             f"(model said {said})")
        elif a["season"] is None or a["episode"] is None:
            t["action"] = "skip"
            t["flag"] = (f"saw \"{seen}\", which is not in this list (wrong show or --season?)" if seen
                         else f"not an episode? {a.get('evidence', '')}".strip())
        elif key not in idx:
            t["action"], t["flag"] = "skip", f"S{key[0]:02d}E{key[1]:02d} is not in the episode list"
        else:
            t["action"], t["pick"] = "rename", key
            conf = a["confidence"]
            if seen and conf == "high":
                conf = "medium"   # it read a title that doesn't match the episode it picked
                t["flag"] = f"read \"{seen}\" but that doesn't match {idx[key]['name']!r}"
            t["conf"] = conf
    claims = {}
    for t in titles:
        if t["action"] == "rename":
            claims.setdefault(t["pick"], []).append(t)
    for key, ts in claims.items():
        if len(ts) > 1:
            for t in ts:
                others = ", ".join(o["label"] for o in ts if o is not t)
                t["conf"] = "low"
                t["flag"] = f"same episode as {others}"


def target_name(show, ep, ext):
    return safe_name(f"{show_label(show)} - S{ep['season']:02d}E{ep['number']:02d} - {ep['name']}") + ext


def print_table(titles, show, eps):
    idx = episode_index(eps)
    width = max(len(t["label"]) for t in titles)
    print()
    for t in titles:
        if t["action"] == "rename":
            new = target_name(show, idx[t["pick"]], t["path"].suffix)
            conf = t.get("conf", "low")
            mark = {"high": " ", "medium": "~", "low": "?"}[conf]
            why = t.get("flag") or (t.get("answer") or {}).get("evidence", "")
            print(f" {mark} {t['label']:<{width}}  {new}")
            print(f"   {'':<{width}}  [{conf}] {why}")
        elif t["action"] == "extra":
            print(f" x {t['label']:<{width}}  -> {EXTRAS_DIR}/  ({t.get('note', 'extra')})")
        elif t["action"] == "custom":
            print(f" * {t['label']:<{width}}  {t['custom_name']}")
            print(f"   {'':<{width}}  [set by you]")
        else:
            why = t.get("flag") or t.get("error") or (t.get("answer") or {}).get("evidence", "") or "no answer"
            print(f" - {t['label']:<{width}}  (leave as is)  {why}")
    print("\n   ' ' high  '~' medium  '?' low/conflict  'x' to extras  '-' left as is  '*' set by you")


def parse_override(cmd, titles, eps):
    m = re.fullmatch(r"(\S+)\s*=\s*(\S+)", cmd)
    if not m:
        return "use tNN=S01E05, tNN=x (extra) or tNN=- (leave as is)"
    lab, val = m.groups()
    t = next((t for t in titles if t["label"].lower() == lab.lower()), None)
    if not t:
        return f"no title called {lab}"
    if val.lower() == "x":
        t["action"], t["note"] = "extra", "marked as extra by you"
    elif val == "-":
        t["action"], t["flag"] = "skip", "left as is by you"
    else:
        key, err = parse_episode(val, eps)
        if err:
            return err
        set_episode(t, key)
    return None


EPISODE_RE = re.compile(r"[sS]?(\d+)[eExX](\d+)")


def parse_episode(val, eps):
    """'S01E05' / '1x05' -> ((1, 5), None), or (None, error message)."""
    em = EPISODE_RE.fullmatch(val.strip())
    if not em:
        return None, f"can't read episode '{val}' (use S01E05 or 1x05)"
    key = (int(em.group(1)), int(em.group(2)))
    if key not in episode_index(eps):
        return None, f"S{key[0]:02d}E{key[1]:02d} is not in the episode list"
    return key, None


def set_episode(t, key):
    t["action"], t["pick"], t["conf"], t["flag"] = "rename", key, "high", "set by you"


# ---------- manual mode (arrow-key list) ----------

ROW_KEYS = ("action", "pick", "conf", "flag", "note", "custom_name")


def snapshot(t):
    return {k: t[k] for k in ROW_KEYS if k in t}


def restore_row(t, snap):
    for k in ROW_KEYS:
        t.pop(k, None)
    t.update(snap)


def manual_mode(titles, show, eps):
    """Full-screen list to set each title's action. Changes are kept only when you choose Done.
    Returns a message when there is no usable terminal, else None."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return "manual mode needs a terminal; type changes like t05=S01E06, t05=x or t05=- instead"
    try:
        import curses
    except ImportError:
        return "manual mode isn't available here (no curses); type changes like t05=S01E06 instead"
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    before = [snapshot(t) for t in titles]
    try:
        done = curses.wrapper(_manual_screen, curses, titles, show, eps)
    except curses.error as e:
        done = False
        msg = f"manual mode failed ({e}); type changes like t05=S01E06 instead"
    else:
        msg = None if done else "manual mode cancelled, nothing changed"
    if not done:
        for t, snap in zip(titles, before):
            restore_row(t, snap)
    return msg


def _row_text(t, show, idx):
    """(marker, main text, confidence or '', second line) for one title."""
    if t["action"] == "rename":
        why = t.get("flag") or (t.get("answer") or {}).get("evidence", "")
        return "A", target_name(show, idx[t["pick"]], t["path"].suffix), t.get("conf", "low"), why
    if t["action"] == "extra":
        return "X", f"-> {EXTRAS_DIR}/", "", t.get("note", "extra")
    if t["action"] == "custom":
        return "R", t["custom_name"], "", "set by you"
    why = t.get("flag") or t.get("error") or (t.get("answer") or {}).get("evidence", "") or "no answer"
    return "I", f"leave as is ({t['name']})", "", why


def _manual_screen(scr, curses, titles, show, eps):
    idx = episode_index(eps)
    curses.curs_set(0)
    scr.keypad(True)
    color = {}
    if curses.has_colors():
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        for n, (name, fg) in enumerate((("high", curses.COLOR_GREEN), ("medium", curses.COLOR_YELLOW),
                                        ("low", curses.COLOR_RED), ("key", curses.COLOR_CYAN)), 1):
            curses.init_pair(n, fg, bg)
            color[name] = curses.color_pair(n)
    width = max(len(t["label"]) for t in titles)
    n_items = len(titles) + 1          # the last item is "Done"
    cur, top, status = 0, 0, ""

    def put(y, x, text, attr=0):
        h, w = scr.getmaxyx()
        if 0 <= y < h and x < w - 1:
            try:
                scr.addnstr(y, x, text, w - 1 - x, attr)
            except curses.error:
                pass

    def ask_line(prompt):
        """Small line editor on the bottom row. Returns the text, or None on Esc."""
        buf = ""
        curses.curs_set(1)
        try:
            while True:
                h, w = scr.getmaxyx()
                scr.move(h - 1, 0)
                scr.clrtoeol()
                line = prompt + buf
                put(h - 1, 0, line[-(w - 2):] if len(line) > w - 2 else line, color.get("key", 0))
                scr.move(h - 1, min(len(line), w - 2))
                k = scr.get_wch()
                if k in ("\n", "\r") or k == curses.KEY_ENTER:
                    return buf.strip()
                if k == "\x1b":
                    return None
                if k in ("\x7f", "\b") or k == curses.KEY_BACKSPACE:
                    buf = buf[:-1]
                elif k == "\x15":                     # Ctrl-U clears the line
                    buf = ""
                elif isinstance(k, str) and k.isprintable():
                    buf += k
        finally:
            curses.curs_set(0)

    while True:
        scr.erase()
        h, w = scr.getmaxyx()
        put(0, 1, show_label(show), curses.A_BOLD)
        hint = "↑↓ move · Enter next"
        put(0, max(1, w - len(hint) - 2), hint, curses.A_DIM)
        body = max(1, h - 3)           # rows between the header and the two footer lines
        heights = [2] * len(titles) + [1]
        # Scroll so the cursor's item is fully on screen.
        top = min(top, cur)
        while sum(heights[top:cur + 1]) > body:
            top += 1
        y = 1
        for i in range(top, n_items):
            if y + heights[i] > body + 1:
                break
            sel = i == cur
            pointer = ">" if sel else " "
            if i == len(titles):
                put(y, 1, f"{pointer}  ──  Done: review and rename  ──",
                    curses.A_REVERSE if sel else curses.A_BOLD)
                y += 1
                continue
            t = titles[i]
            mark, main, conf, why = _row_text(t, show, idx)
            line = f"{pointer} [{mark}] {t['label']:<{width}}  {main}"
            if conf:
                room = w - 3 - len(conf)
                line = (line if len(line) <= room - 2 else line[:room - 3] + "…").ljust(room)
            put(y, 1, line, curses.A_REVERSE if sel else 0)
            if conf:
                put(y, 1 + len(line) + 1, conf, color.get(conf, 0) | (curses.A_BOLD if sel else 0))
            put(y + 1, 6 + width + 2, why, curses.A_DIM)
            y += 2
        put(h - 2, 1, status, color.get("low", curses.A_BOLD))
        keys = "A accept  I ignore (keep name)  X move to extras  R rename…  ·  q/Esc cancel"
        put(h - 1, 1, keys, color.get("key", 0))
        scr.refresh()

        k = scr.get_wch()
        status = ""
        if k in (curses.KEY_UP, "k"):
            cur = max(0, cur - 1)
        elif k in (curses.KEY_DOWN, "j", "\t"):
            cur = min(n_items - 1, cur + 1)
        elif k in (curses.KEY_HOME,):
            cur = 0
        elif k in (curses.KEY_END,):
            cur = n_items - 1
        elif k in ("\n", "\r", curses.KEY_ENTER):
            if cur == len(titles):
                return True
            cur += 1
        elif k in ("q", "Q", "\x1b"):
            return False
        elif k == curses.KEY_RESIZE:
            pass
        elif cur < len(titles) and isinstance(k, str):
            t = titles[cur]
            c = k.lower()
            if c == "a":
                sug = t.get("suggested") or {}
                if sug.get("action") in ("rename", "extra"):
                    restore_row(t, sug)
                else:
                    status = f"{t['label']}: no suggestion to accept, press R to name it"
            elif c == "i":
                restore_row(t, {"action": "skip", "flag": "left as is by you"})
            elif c == "x":
                restore_row(t, {"action": "extra", "note": "marked as extra by you"})
            elif c == "r":
                val = ask_line(f" {t['label']}: episode (S01E06 / 1x06) or a full file name: ")
                if val:
                    if EPISODE_RE.fullmatch(val):
                        key, err = parse_episode(val, eps)
                        if err:
                            status = err
                        else:
                            restore_row(t, {})
                            set_episode(t, key)
                    else:
                        name = safe_name(val)
                        if not name.lower().endswith(t["path"].suffix.lower()):
                            name += t["path"].suffix
                        restore_row(t, {"action": "custom", "custom_name": name})


# ---------- renaming ----------

def sidecar(path):
    return path.with_name("._" + path.name)


def do_renames(folder, titles, show, eps):
    idx = episode_index(eps)
    side = folder / SIDE_DIR
    side.mkdir(exist_ok=True)
    log = side / LOG_NAME
    plan = []
    for t in titles:
        src = t["path"]
        if t["action"] == "rename":
            dst = folder / target_name(show, idx[t["pick"]], src.suffix)
        elif t["action"] == "extra":
            dst = folder / EXTRAS_DIR / src.name
        elif t["action"] == "custom":
            dst = folder / t["custom_name"]
        else:
            continue
        if dst != src:
            plan.append((src, dst))
    dsts = [d for _, d in plan]
    clash = {d for d in dsts if dsts.count(d) > 1} | {d for _, d in plan if d.exists()}
    if clash:
        for d in sorted(clash):
            print(f"  refusing: {d.name} already exists or is used twice", file=sys.stderr)
        sys.exit("nothing renamed")
    stamp = datetime.now().isoformat(timespec="seconds")
    with log.open("a", encoding="utf-8") as fh:
        for src, dst in plan:
            dst.parent.mkdir(exist_ok=True)
            src.rename(dst)
            if sidecar(src).exists() and not sidecar(dst).exists():
                sidecar(src).rename(sidecar(dst))
            fh.write(f"{stamp}\t{src.relative_to(folder)}\t{dst.relative_to(folder)}\n")
            fh.flush()
            print(f"  {src.name}  ->  {dst.relative_to(folder)}")
    print(f"\n{len(plan)} file(s) renamed. Undo with: riptools identify --undo \"{folder}\"")


def undo(folder):
    log = folder / SIDE_DIR / LOG_NAME
    if not log.exists():
        sys.exit(f"nothing to undo (no {SIDE_DIR}/{LOG_NAME})")
    rows = [l.split("\t") for l in log.read_text(encoding="utf-8").splitlines() if l.strip()]
    n = 0
    for _stamp, old, new in reversed(rows):
        src, dst = folder / new, folder / old
        if not src.exists():
            print(f"  skip {new}: not there any more")
            continue
        if dst.exists():
            print(f"  skip {new}: {old} already exists")
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
        if sidecar(src).exists() and not sidecar(dst).exists():
            sidecar(src).rename(sidecar(dst))
        print(f"  {new}  ->  {old}")
        n += 1
    log.rename(log.with_name(f"renames.undone-{datetime.now():%Y%m%d-%H%M%S}.tsv"))
    extras = folder / EXTRAS_DIR
    if extras.is_dir() and not any(extras.iterdir()):
        extras.rmdir()
    print(f"\n{n} rename(s) undone.")


# ---------- cache ----------

def load_cache(folder):
    f = folder / SIDE_DIR / CACHE_NAME
    if f.exists():
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"version": 1, "titles": {}}


def save_cache(folder, cache):
    side = folder / SIDE_DIR
    side.mkdir(exist_ok=True)
    tmp = side / (CACHE_NAME + ".tmp")
    tmp.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(side / CACHE_NAME)


# ---------- main ----------

def main(argv=None, prog=None):
    ap = argparse.ArgumentParser(prog=prog, description="Name the episodes in a folder of disc rips "
                                 "(frames + Claude + TMDb/TVMaze), confirm, then rename in place.")
    ap.add_argument("folder", type=Path, nargs="?", help="folder of .mkv titles from one disc")
    ap.add_argument("--show", help="show name to search for (default: guessed from the folder name)")
    ap.add_argument("--show-id", type=int, help="show id in the episode source (TMDb or TVMaze), skips the search")
    ap.add_argument("--source", choices=("auto", "tmdb", "tvmaze"), default="auto",
                    help="episode list source (default auto: TMDb if a key is set, else TVMaze)")
    ap.add_argument("--set-tmdb-key", action="store_true",
                    help="save a TMDb API key so episode numbers match Jellyfin, then exit")
    ap.add_argument("--season", type=int, help="only consider this season's episodes")
    ap.add_argument("--yes", action="store_true",
                    help="no questions: take the top show match and rename only if every title is high confidence")
    ap.add_argument("--dry-run", action="store_true", help="show the proposed names, rename nothing")
    ap.add_argument("--redo", action="store_true", help="ignore cached answers and ask again")
    ap.add_argument("--all", action="store_true", help="include files already named '... - SxxEyy - ...'")
    ap.add_argument("--window", type=int, default=WINDOW,
                    help=f"seconds of the opening to look at (default {WINDOW})")
    ap.add_argument("--model", help="Claude: sonnet (default), opus, haiku. Local: model id")
    ap.add_argument("--local", action="store_true", help="use a local vision model (LM Studio) instead of Claude")
    ap.add_argument("--local-url", default=LOCAL_URL, help=f"server URL for --local (default {LOCAL_URL})")
    ap.add_argument("--jobs", type=int, default=3, help="titles processed in parallel (default 3)")
    ap.add_argument("--undo", action="store_true", help="reverse the renames logged in riptools/renames.tsv")
    args = ap.parse_args(argv)

    if args.set_tmdb_key:
        set_tmdb_key()
        return
    if args.folder is None:
        ap.error("the folder argument is required")
    term = save_terminal()
    folder = args.folder.expanduser().resolve()
    if not folder.is_dir():
        sys.exit(f"error: {folder} is not a folder")
    if args.undo:
        undo(folder)
        return

    if args.local:
        url = args.local_url.rstrip("/")
        try:
            model = pick_local_model(url, args.model)
        except RuntimeError as e:
            sys.exit(f"error: {e}")
        print(f"Using local model {model} at {url}")
        ask = lambda system, content: ask_local(system, content, model, url)  # noqa: E731
    else:
        model = args.model or "sonnet"
        ask = lambda system, content: ask_claude(system, content, model)  # noqa: E731

    files = sorted(f for f in folder.glob("*.mkv")
                   if not f.name.startswith("._") and (args.all or not NAMED_RE.search(f.name)))
    if not files:
        sys.exit("no .mkv titles to identify (already-named files are skipped; see --all)")

    source = pick_source(args.source)
    print(f"Episode list: {SOURCE_NAMES[source]}"
          + (" (same source as Jellyfin)" if source == "tmdb"
             else " (no TMDb key set; see the README to match Jellyfin's numbering)" if args.source == "auto"
             else ""))
    cache = load_cache(folder)
    try:
        show = choose_show(args, folder, cache, source)
        old = cache.get("show") or {}
        if (old.get("source", "tvmaze"), old.get("id")) != (source, show["id"]):
            cache["titles"] = {}   # different show or source: old answers are meaningless
        cache["show"] = show
        _, eps = load_show(show, specials=args.season == 0)
    except AuthError as e:
        sys.exit(f"error: {e}")
    if args.season is not None:
        eps = [e for e in eps if e["season"] == args.season]
        if not eps:
            sys.exit(f"error: {show['name']} has no season {args.season} on {SOURCE_NAMES[source]}")
    print(f"\n{show_label(show)}  [{source} {show['id']}]  {len(eps)} candidate episode(s), {len(files)} title(s)")
    if len(eps) > SUMMARY_LIMIT:
        print(f"  (over {SUMMARY_LIMIT} episodes: summaries left out; --season N gives better matches)")

    titles = []
    for f in files:
        key = f"{f.name}|{f.stat().st_size}"
        entry = cache["titles"].get(key, {})
        t = {"path": f, "name": f.name, "size": f.stat().st_size, "label": label_of(f), "key": key}
        t["probe"] = entry.get("probe") or probe(f)
        t["same_as"] = entry.get("same_as", {})
        if entry.get("answer") and not args.redo:
            t["answer"] = entry["answer"]
        titles.append(t)

    print("Checking for duplicates and extras...")
    find_duplicates_and_extras(titles)

    lock = threading.Lock()

    def remember(t):
        with lock:
            cache["titles"][t["key"]] = {k: t[k] for k in ("probe", "same_as", "answer") if k in t}
            save_cache(folder, cache)

    for t in titles:
        remember(t)
    todo = [t for t in titles if not t.get("answer") and t.get("status") not in ("duplicate", "extra")]
    if todo:
        print(f"Identifying {len(todo)} title(s) with {'local model' if args.local else 'Claude ' + model}...")
        eps_text = episode_list_text(eps)
        with tempfile.TemporaryDirectory(prefix="riptools-") as work, \
                cf.ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futs = {pool.submit(identify_title, t, show, eps_text, ask, work, args.window): t for t in todo}
            try:
                for n, fut in enumerate(cf.as_completed(futs), 1):
                    t = futs[fut]
                    try:
                        t["answer"] = fut.result()
                        a = t["answer"]
                        got = f"S{a['season']:02d}E{a['episode']:02d}" if a["episode"] else "not an episode"
                        print(f"  [{n}/{len(todo)}] {t['label']}: {got} [{a['confidence']}]"
                              + (f" \"{a['title_seen']}\"" if a.get("title_seen") else ""))
                        remember(t)
                    except UsageLimitError as e:
                        for f in futs:
                            f.cancel()
                        sys.exit(f"\nClaude usage limit hit; finished titles are cached, rerun later.\n{e}")
                    except Exception as e:  # noqa: BLE001
                        t["error"] = f"failed: {e}"
                        print(f"  [{n}/{len(todo)}] {t['label']}: FAILED ({e})")
            except KeyboardInterrupt:
                pool.shutdown(cancel_futures=True)
                sys.exit("\ninterrupted (finished titles are cached)")

    restore_terminal(term)
    build_proposals(titles, eps)
    for t in titles:
        t["suggested"] = snapshot(t)   # what manual mode's "A accept" goes back to
    print_table(titles, show, eps)

    if args.dry_run:
        print("\nDry run: nothing renamed.")
        return
    if args.yes:
        unsure = [t["label"] for t in titles if t["action"] == "rename" and t.get("conf") != "high"]
        if unsure:
            sys.exit(f"\n--yes: not renaming, these need a look: {', '.join(unsure)}")
    else:
        while True:
            print("\nPress Enter to rename as shown  ·  m = choose title by title  ·  q = quit")
            try:
                cmd = input("> ").strip()
            except EOFError:
                cmd = "q"
            if cmd.lower() in ("q", "quit"):
                print("Nothing renamed (answers are cached).")
                return
            if not cmd:
                break
            if cmd.lower() == "m":
                restore_terminal(term)
                msg = manual_mode(titles, show, eps)
                if msg:
                    print(f"  {msg}")
                print_table(titles, show, eps)
                continue
            err = None
            for part in cmd.split(","):
                err = parse_override(part.strip(), titles, eps) or err
            if err:
                print(f"  {err}")
            print_table(titles, show, eps)
    do_renames(folder, titles, show, eps)


if __name__ == "__main__":
    main()
