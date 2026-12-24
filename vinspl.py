#!/usr/bin/env python3
"""vinspl: split a recording of one vinyl album side into tagged track files.

Give it the side recording plus the artist and album. It looks up the vinyl
tracklist on MusicBrainz, works out which side the file is (by comparing
lengths), finds the gaps between tracks near where the expected durations say
they should be, and writes one tagged file per track.

Needs Python 3.9+ and ffmpeg/ffprobe on PATH. No Python packages required.

Examples:
  vinspl.py "Side A.wav" -a "Fleetwood Mac" -A "Rumours"
  vinspl.py side1.flac side2.flac -a "Miles Davis" -A "Kind of Blue" --dry-run
  vinspl.py rec.wav -a X -A Y --side B --release <musicbrainz-release-id>
  vinspl.py rec.wav -a X -A Y --tracklist tracks.json   # offline, no lookup
"""
from __future__ import annotations

import argparse
import array
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

__version__ = "0.1.0"

MB_ROOT = "https://musicbrainz.org/ws/2"
USER_AGENT = f"vinspl/{__version__} ( personal vinyl side splitter )"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "vinspl"

ENV_RATE = 100          # envelope frames per second (10 ms hop)
DECODE_RATE = 8000      # Hz, mono, for analysis only


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------

@dataclass
class Track:
    title: str
    length: float | None      # seconds, None if unknown
    number: str = ""          # as printed on the sleeve, e.g. "A3"
    position: int = 0         # album-wide position, 1-based
    artist: str | None = None
    recording_id: str | None = None
    track_id: str | None = None


@dataclass
class Side:
    label: str                # "A", "B", ...
    disc: int
    tracks: list[Track]

    @property
    def total(self) -> float | None:
        if any(t.length is None for t in self.tracks):
            return None
        return sum(t.length for t in self.tracks)


@dataclass
class Release:
    title: str
    artist: str
    sides: list[Side]
    date: str = ""
    mbid: str | None = None
    group_mbid: str | None = None
    discs: int = 1
    total_tracks: int = 0
    notes: list[str] = field(default_factory=list)
    discogs_id: str | None = None
    cover_url: str | None = None      # direct image URL (Discogs)

    @property
    def url(self) -> str:
        if self.mbid:
            return f"https://musicbrainz.org/release/{self.mbid}"
        if self.discogs_id:
            return f"https://www.discogs.com/release/{self.discogs_id}"
        return ""


# --------------------------------------------------------------------------
# MusicBrainz
# --------------------------------------------------------------------------

_last_req = 0.0


def mb_get(path: str, params: dict) -> dict:
    global _last_req
    params = dict(params, fmt="json")
    url = f"{MB_ROOT}/{path}?{urllib.parse.urlencode(params)}"
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = re.sub(r"[^A-Za-z0-9]+", "_", f"{path}_{sorted(params.items())}")[:200]
    cached = CACHE_DIR / f"{key}.json"
    if cached.exists() and time.time() - cached.stat().st_mtime < 30 * 86400:
        return json.loads(cached.read_text())
    wait = 1.1 - (time.time() - _last_req)   # MusicBrainz asks for <= 1 req/s
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
            break
        except urllib.error.HTTPError as e:
            if e.code == 503 and attempt < 2:
                time.sleep(2 + attempt * 2)
                continue
            raise
    _last_req = time.time()
    cached.write_text(json.dumps(data))
    return data


def _lucene(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def mb_search_vinyl(artist: str, album: str, limit: int = 25) -> list[dict]:
    q = f"release:{_lucene(album)} AND artist:{_lucene(artist)}"
    res = mb_get("release", {"query": q + " AND format:vinyl", "limit": limit})
    rels = res.get("releases", [])
    if not rels:   # some entries lack the format in the index; widen
        res = mb_get("release", {"query": q, "limit": limit})
        rels = res.get("releases", [])
    return rels


def _artist_credit(ac: list | None) -> str:
    if not ac:
        return ""
    return "".join(c.get("name", c.get("artist", {}).get("name", "")) + c.get("joinphrase", "")
                   for c in ac)


def _is_vinyl(fmt: str | None) -> bool:
    return bool(fmt) and "vinyl" in fmt.lower()


def release_from_mb(data: dict) -> Release:
    rel = Release(title=data.get("title", ""), artist=_artist_credit(data.get("artist-credit")),
                  sides=[], date=data.get("date", "") or "", mbid=data.get("id"),
                  group_mbid=(data.get("release-group") or {}).get("id"))
    media = [m for m in data.get("media", []) if _is_vinyl(m.get("format"))] or data.get("media", [])
    rel.discs = len(media)
    pos = 0
    for disc_i, m in enumerate(media, 1):
        raw = []
        for t in m.get("tracks", []):
            pos += 1
            rec = t.get("recording") or {}
            length = t.get("length") or rec.get("length")
            raw.append(Track(title=t.get("title") or rec.get("title", ""),
                             length=length / 1000.0 if length else None,
                             number=str(t.get("number", "")), position=pos,
                             artist=_artist_credit(t.get("artist-credit")) or None,
                             recording_id=rec.get("id"), track_id=t.get("id")))
        rel.sides.extend(split_into_sides(raw, disc_i, rel))
    rel.total_tracks = pos
    return rel


def split_into_sides(tracks: list[Track], disc: int, rel: Release) -> list[Side]:
    """Group a medium's tracks into sides using sleeve numbers like A1, B2."""
    letters = [re.match(r"^\s*([A-Za-z]+)", t.number) for t in tracks]
    if tracks and all(letters):
        sides: dict[str, list[Track]] = {}
        for t, m in zip(tracks, letters):
            sides.setdefault(m.group(1).upper(), []).append(t)
        return [Side(k, disc, v) for k, v in sides.items()]
    # Plain numbering: guess the side break as the point closest to half the
    # running time. Marked as a guess in the output.
    if len(tracks) < 2 or any(t.length is None for t in tracks):
        return [Side(chr(ord("A") + 2 * (disc - 1)), disc, tracks)]
    total = sum(t.length for t in tracks)
    acc, best, best_i = 0.0, float("inf"), 1
    for i, t in enumerate(tracks[:-1], 1):
        acc += t.length
        if abs(acc - total / 2) < best:
            best, best_i = abs(acc - total / 2), i
    a = chr(ord("A") + 2 * (disc - 1))
    b = chr(ord(a) + 1)
    rel.notes.append(f"disc {disc} has no side letters; guessed the {a}/{b} break after track {best_i}")
    return [Side(a, disc, tracks[:best_i]), Side(b, disc, tracks[best_i:])]


def candidate_releases(artist: str, album: str, max_fetch: int) -> list[Release]:
    hits = mb_search_vinyl(artist, album)
    if not hits:
        sys.exit(f"MusicBrainz found no release for {artist!r} / {album!r}. "
                 "Check spelling, or pass --release or --tracklist.")
    def rank(h):
        vinyl = any(_is_vinyl(m.get("format")) for m in h.get("media", []))
        return (-int(vinyl), -int(h.get("score", 0)))
    hits.sort(key=rank)
    out, seen_layouts = [], set()
    for h in hits:
        if len(out) >= max_fetch:
            break
        data = mb_get(f"release/{h['id']}", {"inc": "recordings artist-credits release-groups"})
        rel = release_from_mb(data)
        layout = tuple((s.label, len(s.tracks), round(s.total or 0)) for s in rel.sides)
        if layout in seen_layouts:      # same pressing layout as one we have
            continue
        seen_layouts.add(layout)
        out.append(rel)
    return out


def release_from_file(path: Path, artist: str, album: str) -> Release:
    """Offline tracklist: JSON list of {"side","title","length"} (length "m:ss" or seconds)."""
    items = json.loads(path.read_text())
    if isinstance(items, dict):
        items = items["tracks"]
    rel = Release(title=album, artist=artist, sides=[])
    sides: dict[str, list[Track]] = {}
    for i, it in enumerate(items, 1):
        ln = it.get("length")
        if isinstance(ln, str):
            parts = [float(p) for p in ln.split(":")]
            ln = sum(p * 60 ** k for k, p in enumerate(reversed(parts)))
        label = str(it.get("side", "A")).upper()
        sides.setdefault(label, []).append(
            Track(title=it["title"], length=ln, number=f"{label}{len(sides.get(label, [])) + 1}",
                  position=i, artist=it.get("artist")))
    rel.sides = [Side(k, 1 + (ord(k[0]) - ord("A")) // 2, v) for k, v in sides.items()]
    rel.total_tracks = len(items)
    rel.discs = max(s.disc for s in rel.sides)
    return rel


# --------------------------------------------------------------------------
# Discogs
# --------------------------------------------------------------------------

DISCOGS_ROOT = "https://api.discogs.com"
DISCOGS_TOKEN_FILE = Path.home() / ".config" / "vinspl" / "discogs_token"
_discogs_last = 0.0


def discogs_token(cli: str | None = None) -> str | None:
    if cli:
        return cli
    if os.environ.get("DISCOGS_TOKEN"):
        return os.environ["DISCOGS_TOKEN"].strip()
    if DISCOGS_TOKEN_FILE.exists():
        return DISCOGS_TOKEN_FILE.read_text().strip() or None
    return None


def discogs_get(path: str, params: dict | None, token: str | None) -> dict:
    global _discogs_last
    params = params or {}
    url = f"{DISCOGS_ROOT}/{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = "discogs_" + re.sub(r"[^A-Za-z0-9]+", "_", f"{path}_{sorted(params.items())}")[:180] \
        + ("_auth" if token else "")
    cached = CACHE_DIR / f"{key}.json"
    if cached.exists() and time.time() - cached.stat().st_mtime < 30 * 86400:
        return json.loads(cached.read_text())
    wait = (1.1 if token else 2.5) - (time.time() - _discogs_last)   # 60/min, 25/min without token
    if wait > 0:
        time.sleep(wait)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.discogs.v2.discogs+json"}
    if token:
        headers["Authorization"] = f"Discogs token={token}"
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
            break
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(15 * (attempt + 1))
                continue
            if e.code == 401:
                sys.exit("Discogs refused the request: the token is missing or wrong. "
                         f"Put a personal access token in {DISCOGS_TOKEN_FILE} or $DISCOGS_TOKEN "
                         "(make one at https://www.discogs.com/settings/developers).")
            if e.code == 404:
                sys.exit(f"Discogs has no {path}")
            raise
    _discogs_last = time.time()
    cached.write_text(json.dumps(data))
    return data


def parse_discogs_id(s: str) -> str:
    """Accept '123456', 'r123456', '[r123456]' or a discogs.com release URL."""
    m = re.search(r"release/(\d+)", s) or re.fullmatch(r"\[?r?(\d+)\]?", s.strip())
    if not m:
        sys.exit(f"Can't read a Discogs release id from {s!r}")
    return m.group(1)


def _dur(s: str | None) -> float | None:
    if not s or not s.strip():
        return None
    try:
        parts = [float(p) for p in s.strip().split(":")]
    except ValueError:
        return None
    return sum(p * 60 ** k for k, p in enumerate(reversed(parts))) or None


def _discogs_artists(arts: list | None) -> str:
    if not arts:
        return ""
    out = ""
    for a in arts:
        name = a.get("anv") or a.get("name", "")
        name = re.sub(r"\s\(\d+\)$", "", name)          # "Nirvana (2)" -> "Nirvana"
        join = (a.get("join") or "").strip()
        if join == ",":
            out += name + ", "
        elif join:
            out += f"{name} {join} "
        else:
            out += name + " "
    return out.strip().rstrip(",")


def release_from_discogs(data: dict) -> Release:
    rel = Release(title=data.get("title", ""), artist=_discogs_artists(data.get("artists")),
                  sides=[], date=str(data.get("released") or data.get("year") or ""),
                  discogs_id=str(data.get("id")))
    imgs = data.get("images") or []
    prim = [i for i in imgs if i.get("type") == "primary"] or imgs
    if prim:
        rel.cover_url = prim[0].get("uri") or None
    flat: list[tuple[str, Track]] = []
    pos = 0
    for t in data.get("tracklist", []):
        kind = t.get("type_", "track")
        if kind == "heading":
            continue
        position = (t.get("position") or "").strip()
        if kind == "index":                  # medley/suite: one track, length of its parts
            subs = t.get("sub_tracks") or []
            length = _dur(t.get("duration"))
            if length is None and subs and all(_dur(x.get("duration")) for x in subs):
                length = sum(_dur(x.get("duration")) for x in subs)
            if not position and subs:
                position = re.sub(r"[a-z.]+$", "", (subs[0].get("position") or "").strip())
        else:
            length = _dur(t.get("duration"))
        m = re.match(r"^\s*(?:\d+-)?([A-Za-z]+)", position)
        if not m:
            continue                         # unnumbered extras (e.g. "Video")
        pos += 1
        flat.append((m.group(1).upper(),
                     Track(title=t.get("title", ""), length=length, number=position or m.group(1),
                           position=pos, artist=_discogs_artists(t.get("artists")) or None)))
    if not flat:
        sys.exit(f"Discogs release {rel.discogs_id} has no side-numbered tracks (A1, B1, ...). "
                 "Is it a vinyl release?")
    sides: dict[str, list[Track]] = {}
    for label, tr in flat:
        sides.setdefault(label, []).append(tr)
    rel.sides = [Side(k, 1 + (ord(k[0]) - ord("A")) // 2, v) for k, v in sides.items()]
    rel.discs = max(s.disc for s in rel.sides)
    rel.total_tracks = pos
    missing = sum(1 for _, tr in flat if tr.length is None)
    if missing:
        rel.notes.append(f"Discogs lists no length for {missing} of {pos} tracks; "
                         "cuts for those come from the gaps alone")
    return rel


def discogs_candidates(artist: str, album: str, token: str | None, max_fetch: int) -> list[Release]:
    if not token:
        sys.exit("Searching Discogs needs a personal access token (free: "
                 "https://www.discogs.com/settings/developers). Save it to "
                 f"{DISCOGS_TOKEN_FILE} or set $DISCOGS_TOKEN. "
                 "Or pass a release with --discogs <id or URL>, which works without one.")
    res = discogs_get("database/search", {"type": "release", "artist": artist,
                                          "release_title": album, "format": "Vinyl",
                                          "per_page": 25}, token)
    hits = res.get("results", [])
    if not hits:
        sys.exit(f"Discogs found no vinyl release for {artist!r} / {album!r}.")
    out, seen = [], set()
    for h in hits:
        if len(out) >= max_fetch:
            break
        rel = release_from_discogs(discogs_get(f"releases/{h['id']}", None, token))
        layout = tuple((s.label, len(s.tracks), round(s.total or 0)) for s in rel.sides)
        if layout in seen:
            continue
        seen.add(layout)
        out.append(rel)
    # releases with full lengths first: they can be matched to the file
    out.sort(key=lambda r: -sum(1 for s in r.sides if s.total))
    return out


# --------------------------------------------------------------------------
# Audio analysis
# --------------------------------------------------------------------------

def need(tool: str):
    if not shutil.which(tool):
        sys.exit(f"{tool} not found on PATH. Install ffmpeg (e.g. `brew install ffmpeg`).")


def probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams",
                          "-select_streams", "a:0", "-of", "json", str(path)],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def envelope_db(path: Path) -> list[float]:
    """Loudness envelope in dBFS, ENV_RATE frames/s, from a 8 kHz mono decode."""
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1",
                          "-ar", str(DECODE_RATE), "-f", "s16le", "-"],
                         stdout=subprocess.PIPE)
    hop = DECODE_RATE // ENV_RATE
    env: list[float] = []
    buf = b""
    chunk_bytes = hop * 2 * 1000
    while True:
        data = p.stdout.read(chunk_bytes)
        if not data:
            break
        buf += data
        usable = len(buf) - len(buf) % (hop * 2)
        a = array.array("h")
        a.frombytes(buf[:usable])
        if sys.byteorder == "big":
            a.byteswap()
        buf = buf[usable:]
        for i in range(0, len(a), hop):
            seg = a[i:i + hop]
            ms = sum(x * x for x in seg) / hop
            env.append(10 * math.log10(ms / (32768.0 ** 2) + 1e-12))
    p.wait()
    if p.returncode:
        sys.exit(f"ffmpeg could not decode {path}")
    return env


def smooth(env: list[float], width: int) -> list[float]:
    """Moving average in the power domain (so clicks don't dominate as much as max would)."""
    pw = [10 ** (v / 10) for v in env]
    out, acc, half = [], 0.0, width // 2
    pref = [0.0]
    for v in pw:
        acc += v
        pref.append(acc)
    n = len(pw)
    for i in range(n):
        lo, hi = max(0, i - half), min(n, i + half + 1)
        out.append(10 * math.log10((pref[hi] - pref[lo]) / (hi - lo) + 1e-12))
    return out


def percentile(vals: list[float], q: float) -> float:
    s = sorted(vals)
    return s[min(len(s) - 1, max(0, int(q * len(s))))]


@dataclass
class Analysis:
    env: list[float]          # smoothed dB per frame
    floor: float              # surface-noise level
    music: float              # typical music level
    start: float              # seconds where music begins
    end: float                # seconds where music ends
    duration: float


def analyse(path: Path) -> Analysis:
    raw = envelope_db(path)
    env = smooth(raw, 30)                       # 300 ms window
    floor = percentile(env, 0.03)
    music = percentile(env, 0.60)
    thresh = floor + 0.35 * (music - floor)     # well above crackle, below quiet music
    above = [v > thresh for v in env]
    # music starts at first point that stays above threshold for 1 s
    run = ENV_RATE
    start_i, end_i = 0, len(env)
    for i in range(len(env) - run):
        if all(above[i:i + run]):
            start_i = i
            break
    for i in range(len(env) - 1, run, -1):
        if all(above[i - run:i]):
            end_i = i
            break
    return Analysis(env, floor, music, start_i / ENV_RATE, end_i / ENV_RATE, len(env) / ENV_RATE)


# --------------------------------------------------------------------------
# Matching and boundary finding
# --------------------------------------------------------------------------

def pick_side(an: Analysis, releases: list[Release], forced: str | None,
              used: set = frozenset()) -> tuple[Release, Side, float]:
    """Return the (release, side) whose total length best fits the music in the file."""
    best = None
    music_len = an.end - an.start
    for rel in releases:
        for side in rel.sides:
            if forced and side.label != forced.upper():
                continue
            if not forced and side.label in used:   # each file gets a different side
                continue
            tot = side.total
            if tot is None:
                if forced or len(rel.sides) == 1:
                    err = 0.0
                else:
                    continue
            else:
                err = abs(music_len - tot) / tot
            if best is None or err < best[2]:
                best = (rel, side, err)
    if best is None and not forced:
        # no lengths to compare: take the next unused side in sleeve order
        for rel in releases:
            for side in sorted(rel.sides, key=lambda s: s.label):
                if side.label not in used:
                    rel.notes.append(f"track lengths unknown, so this file was taken as side "
                                     f"{side.label} by order; pass --side if that's wrong")
                    return rel, side, 0.0
    if best is None:
        sys.exit(f"No side {forced!r} in the tracklist." if forced else "No sides left to assign.")
    return best


def gap_guesses(an: Analysis, n: int) -> list[float] | None:
    """With no listed lengths: take the n-1 most convincing silences as boundaries
    and return the implied track lengths."""
    if n < 2:
        return [an.end - an.start]
    env, span = an.env, max(1e-6, an.music - an.floor)
    thresh = an.floor + 0.25 * span
    lo, hi = int((an.start + 15) * ENV_RATE), int((an.end - 15) * ENV_RATE)
    gaps, i = [], lo
    while i < hi:
        if env[i] < thresh:
            j = i
            while j < hi and env[j] < thresh:
                j += 1
            depth = 1 - (min(env[i:j]) - an.floor) / span
            gaps.append(((j - i) / ENV_RATE * depth, (i + j) / 2 / ENV_RATE))
            i = j
        else:
            i += 1
    chosen: list[float] = []
    for score, t in sorted(gaps, reverse=True):
        if all(abs(t - c) > 15 for c in chosen):
            chosen.append(t)
        if len(chosen) == n - 1:
            break
    if len(chosen) < n - 1:
        return None
    pts = [an.start] + sorted(chosen) + [an.end]
    return [b - a for a, b in zip(pts, pts[1:])]


def find_cuts(an: Analysis, side: Side, window: float, gap_mode: str) -> tuple[list[float], list[dict]]:
    """Return cut times (len = tracks+1) and per-boundary diagnostics."""
    lengths = [t.length for t in side.tracks]
    n = len(lengths)
    music_len = an.end - an.start
    known = [l for l in lengths if l is not None]
    if len(known) == n:
        pass
    elif not known:
        guess = gap_guesses(an, n)
        if guess:
            lengths = guess
            window = min(window, 4.0)
        else:
            lengths = [music_len / n] * n
    else:
        fill = max(20.0, (music_len - sum(known)) / (n - len(known)))
        lengths = [l if l is not None else fill for l in lengths]
    scale = music_len / sum(lengths)            # absorbs turntable speed / listing slop
    expected, acc = [], an.start
    for l in lengths[:-1]:
        acc += l * scale
        expected.append(acc)

    env = an.env
    span = max(1e-6, an.music - an.floor)
    cuts = [max(0.0, an.start - 0.5)]
    info = []
    prev = cuts[0]
    for k, exp in enumerate(expected):
        # allow a wider search for longer sides, but never past neighbours
        w = max(window, 0.02 * music_len)
        lo = max(prev + 5.0, exp - w)
        nxt = expected[k + 1] if k + 1 < len(expected) else an.end
        hi = min(nxt - 5.0, exp + w)
        lo_i, hi_i = int(lo * ENV_RATE), int(hi * ENV_RATE)
        if hi_i <= lo_i:
            lo_i, hi_i = int((exp - 2) * ENV_RATE), int((exp + 2) * ENV_RATE)
        best_i, best_score = None, float("inf")
        for i in range(max(0, lo_i), min(len(env), hi_i)):
            level = (env[i] - an.floor) / span            # 0 = surface noise, 1 = music
            dist = abs(i / ENV_RATE - exp) / w            # 0..1
            score = level + 0.15 * dist * dist
            if score < best_score:
                best_i, best_score = i, score
        # grow the gap around the dip while it stays quiet
        dip = env[best_i]
        quiet = dip + max(6.0, 0.2 * (an.music - dip))
        a = b = best_i
        while a > 0 and env[a - 1] <= quiet:
            a -= 1
        while b < len(env) - 1 and env[b + 1] <= quiet:
            b += 1
        g0, g1 = a / ENV_RATE, b / ENV_RATE
        if gap_mode == "start":       # cut right before the next track (keep gap on previous)
            cut = max(g0, g1 - 0.25)
        elif gap_mode == "end":       # cut right after previous track ends
            cut = min(g1, g0 + 0.25)
        else:
            cut = (g0 + g1) / 2
        rel_level = (dip - an.floor) / span
        conf = "high" if rel_level < 0.2 and g1 - g0 >= 0.8 else "medium" if rel_level < 0.45 else "low"
        info.append({"expected": exp, "cut": cut, "gap": (g0, g1), "dip_db": dip,
                     "confidence": conf})
        cuts.append(cut)
        prev = cut
    cuts.append(min(an.duration, an.end + 1.5))
    return cuts, info


# --------------------------------------------------------------------------
# Cover art
# --------------------------------------------------------------------------

LOCAL_COVERS = ("cover.jpg", "cover.png", "folder.jpg", "folder.png", "front.jpg", "front.png")


def find_cover(rel: Release, src: Path, size: str) -> Path | None:
    """Front cover from the Cover Art Archive (release, then release group),
    else an image named cover/folder/front next to the recording."""
    if rel.cover_url:
        dest = CACHE_DIR / f"cover_discogs_{rel.discogs_id}"
        if dest.exists():
            return dest
        try:
            headers = {"User-Agent": USER_AGENT}
            tok = discogs_token()
            if tok:
                headers["Authorization"] = f"Discogs token={tok}"
            with urllib.request.urlopen(urllib.request.Request(rel.cover_url, headers=headers),
                                        timeout=60) as r:
                data = r.read()
            if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n":
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                return dest
        except Exception:
            pass
    ids = [("release", rel.mbid), ("release-group", rel.group_mbid)]
    for kind, mbid in ids:
        if not mbid:
            continue
        dest = CACHE_DIR / f"cover_{kind}_{mbid}_{size}"
        if dest.exists():
            return dest
        suffix = "" if size == "full" else f"-{size}"
        url = f"https://coverartarchive.org/{kind}/{mbid}/front{suffix}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
        except Exception:
            continue
        if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n":
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            return dest
    for name in LOCAL_COVERS:
        if (src.parent / name).exists():
            return src.parent / name
    return None


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

FORMATS = {
    "flac": (".flac", ["-c:a", "flac", "-compression_level", "8"]),
    "mp3": (".mp3", ["-c:a", "libmp3lame", "-q:a", "0", "-id3v2_version", "3"]),
    "m4a": (".m4a", ["-c:a", "aac", "-b:a", "256k"]),
    "alac": (".m4a", ["-c:a", "alac"]),
    "wav": (".wav", ["-c:a", "pcm_s16le"]),
}


def safe(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")
    return name or "untitled"


def fmt_t(s: float) -> str:
    return f"{int(s // 60)}:{s % 60:05.2f}"


def write_tracks(src: Path, rel: Release, side: Side, cuts: list[float], outdir: Path,
                 fmt: str, template: str, overwrite: bool, cover: Path | None = None) -> list[Path]:
    ext, codec = FORMATS[fmt]
    outdir.mkdir(parents=True, exist_ok=True)
    written = []
    for t, (a, b) in zip(side.tracks, zip(cuts, cuts[1:])):
        name = template.format(n=t.position, side=side.label, num=t.number, title=t.title,
                               artist=t.artist or rel.artist, album=rel.title, disc=side.disc)
        dest = outdir / (safe(name) + ext)
        meta = {
            "title": t.title, "artist": t.artist or rel.artist, "album_artist": rel.artist,
            "album": rel.title, "track": f"{t.position}/{rel.total_tracks}",
            "disc": f"{side.disc}/{rel.discs}", "date": rel.date[:4] if rel.date else "",
            "comment": f"Vinyl side {side.label}, track {t.number}",
        }
        if rel.discogs_id:
            meta["DISCOGS_RELEASE_ID"] = rel.discogs_id
        if rel.mbid:
            meta.update({"MUSICBRAINZ_ALBUMID": rel.mbid,
                         "MUSICBRAINZ_RELEASEGROUPID": rel.group_mbid or "",
                         "MUSICBRAINZ_TRACKID": t.recording_id or "",
                         "MUSICBRAINZ_RELEASETRACKID": t.track_id or ""})
        cmd = ["ffmpeg", "-v", "error", "-y" if overwrite else "-n",
               "-ss", f"{a:.3f}", "-to", f"{b:.3f}", "-i", str(src)]
        if cover and fmt != "wav":
            cmd += ["-i", str(cover), "-map", "0:a:0", "-map", "1:v:0", "-c:v", "copy",
                    "-disposition:v:0", "attached_pic",
                    "-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"]
        else:
            cmd += ["-map", "0:a:0"]
        cmd += ["-map_metadata", "-1", *codec]
        for k, v in meta.items():
            if v:
                cmd += ["-metadata", f"{k}={v}"]
        cmd.append(str(dest))
        subprocess.run(cmd, check=True)
        written.append(dest)
    return written


def write_cue(src: Path, rel: Release, side: Side, cuts: list[float], dest: Path):
    lines = [f'PERFORMER "{rel.artist}"', f'TITLE "{rel.title} (Side {side.label})"',
             f'FILE "{src.name}" WAVE']
    for i, (t, c) in enumerate(zip(side.tracks, cuts), 1):
        f = round(c * 75)
        lines += [f"  TRACK {i:02d} AUDIO", f'    TITLE "{t.title}"',
                  f'    PERFORMER "{t.artist or rel.artist}"',
                  f"    INDEX 01 {f // 4500:02d}:{f // 75 % 60:02d}:{f % 75:02d}"]
    dest.write_text("\n".join(lines) + "\n")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__.split("\n\n", 2)[2])
    ap.add_argument("files", nargs="+", type=Path, help="recording(s), one album side each")
    ap.add_argument("-a", "--artist", help="artist (not needed with --release)")
    ap.add_argument("-A", "--album", help="album (not needed with --release)")
    ap.add_argument("-s", "--side", help="side letter (A, B, ...); default: detect from length. "
                                         "With several files, give one letter per file, comma-separated")
    ap.add_argument("-r", "--release", help="MusicBrainz release id to use instead of searching")
    ap.add_argument("-d", "--discogs", metavar="ID_OR_URL",
                    help="Discogs release id or URL to use (no token needed)")
    ap.add_argument("--source", choices=["auto", "musicbrainz", "discogs"], default="auto",
                    help="where to search: auto tries MusicBrainz, then Discogs if MusicBrainz has "
                         "nothing usable and you have a Discogs token (default auto)")
    ap.add_argument("--discogs-token", help=f"Discogs personal access token (better: put it in "
                                            f"{DISCOGS_TOKEN_FILE} or $DISCOGS_TOKEN)")
    ap.add_argument("--tracklist", type=Path, help="offline tracklist JSON instead of MusicBrainz")
    ap.add_argument("-o", "--out", type=Path, help="output folder (default: '<artist> - <album>' in the current directory)")
    ap.add_argument("-f", "--format", choices=sorted(FORMATS), default="alac",
                    help="output format (default: alac, Apple Lossless in .m4a)")
    ap.add_argument("--cover", type=Path, help="image to embed as album art (default: fetch the "
                    "front cover from the Cover Art Archive)")
    ap.add_argument("--cover-size", choices=["250", "500", "1200", "full"], default="1200",
                    help="Cover Art Archive image size in px (default 1200)")
    ap.add_argument("--no-cover", action="store_true", help="don't embed album art")
    ap.add_argument("--name", default="{n:02d} - {title}",
                    help="filename template; fields: n side num title artist album disc "
                         "(default: '{n:02d} - {title}')")
    ap.add_argument("--gap", choices=["middle", "start", "end"], default="middle",
                    help="where to cut inside the silence between tracks")
    ap.add_argument("--window", type=float, default=12.0,
                    help="seconds either side of the expected boundary to search (default 12)")
    ap.add_argument("--candidates", type=int, default=5,
                    help="how many MusicBrainz vinyl releases to compare (default 5)")
    ap.add_argument("--cue", action="store_true", help="also write a .cue sheet next to the input")
    ap.add_argument("-n", "--dry-run", action="store_true", help="show the plan, write nothing")
    ap.add_argument("-y", "--overwrite", action="store_true")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)

    if not (args.release or args.discogs) and not (args.artist and args.album):
        ap.error("give the artist and album (-a \"Artist\" -A \"Album\"), "
                 "or a release with --release (MusicBrainz) or --discogs")
    need("ffmpeg"); need("ffprobe")
    for f in args.files:
        if not f.exists():
            sys.exit(f"No such file: {f}")
    token = discogs_token(args.discogs_token)
    forced = [s.strip() for s in args.side.split(",")] if args.side else [None] * len(args.files)
    if len(forced) != len(args.files):
        sys.exit("--side needs one letter per file")

    if args.tracklist:
        releases = [release_from_file(args.tracklist, args.artist, args.album)]
    elif args.discogs:
        releases = [release_from_discogs(discogs_get(f"releases/{parse_discogs_id(args.discogs)}",
                                                     None, token))]
    elif args.release:
        releases = [release_from_mb(mb_get(f"release/{args.release}",
                                           {"inc": "recordings artist-credits release-groups"}))]
    elif args.source == "discogs":
        print(f"Looking up {args.artist} / {args.album} on Discogs...", file=sys.stderr)
        releases = discogs_candidates(args.artist, args.album, token, args.candidates)
    else:
        print(f"Looking up {args.artist} / {args.album} on MusicBrainz...", file=sys.stderr)
        try:
            releases = candidate_releases(args.artist, args.album, args.candidates)
        except SystemExit:
            if args.source == "musicbrainz" or not token:
                raise
            releases = []
        usable = any(s.total for r in releases for s in r.sides)
        if not usable and args.source == "auto" and token:
            print("MusicBrainz has no vinyl tracklist with lengths; trying Discogs...",
                  file=sys.stderr)
            releases = discogs_candidates(args.artist, args.album, token, args.candidates) + releases

    chosen_release = None
    used: set[str] = set()
    for f, fs in zip(args.files, forced):
        print(f"\n== {f.name}", file=sys.stderr)
        an = analyse(f)
        pool = [chosen_release] if chosen_release else releases
        rel, side, err = pick_side(an, pool, fs, used)
        used.add(side.label)
        chosen_release = rel           # keep later files on the same pressing
        for note in rel.notes:
            print(f"note: {note}", file=sys.stderr)
        tot = side.total
        print(f"Release: {rel.artist} - {rel.title} ({rel.date or 'no date'})  {rel.url}")
        print(f"Side {side.label}: {len(side.tracks)} tracks, listed {fmt_t(tot) if tot else '?'}, "
              f"music in file {fmt_t(an.end - an.start)} ({fmt_t(an.start)} to {fmt_t(an.end)})"
              + ("" if fs or not tot else f", match off by {err:.1%}"))
        if err > 0.08 and not fs:
            print("warning: length doesn't fit any side well; check the result or pass --side/--release",
                  file=sys.stderr)
        cuts, info = find_cuts(an, side, args.window, args.gap)
        for i, t in enumerate(side.tracks):
            line = f"  {t.number:>4}  {fmt_t(cuts[i]):>9} - {fmt_t(cuts[i + 1]):>9}  {t.title}"
            if i < len(info):
                d = info[i]
                line += (f"\n        cut {fmt_t(d['cut'])} (expected {fmt_t(d['expected'])}, "
                         f"gap {d['gap'][1] - d['gap'][0]:.1f}s at {d['dip_db']:.0f} dB, "
                         f"{d['confidence']} confidence)")
            print(line)
        if args.cue:
            cue = f.with_suffix(f".side{side.label}.cue")
            write_cue(f, rel, side, cuts, cue)
            print(f"Wrote {cue}")
        if args.dry_run:
            continue
        outdir = args.out or Path.cwd() / safe(f"{rel.artist} - {rel.title}")
        cover = None
        if not args.no_cover:
            cover = args.cover or find_cover(rel, f, args.cover_size)
            print(f"Cover art: {cover}" if cover else "Cover art: none found (use --cover FILE)",
                  file=sys.stderr)
        written = write_tracks(f, rel, side, cuts, outdir, args.format, args.name, args.overwrite,
                               cover)
        print(f"Wrote {len(written)} files to {outdir}")


if __name__ == "__main__":
    main()
