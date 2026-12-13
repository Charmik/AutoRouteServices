#!/usr/bin/env python3
"""Download public Komoot tours, parallel-safe across many servers over NFS.

The ID space is split into fixed-size BLOCKS (KOMOOT_BLOCK_SIZE ids each). Workers
claim a block by atomically creating a claim file (open O_CREAT|O_EXCL — the one
NFS-atomic primitive), process every id in it, then write a per-block index part
and delete their claim. No shared counter, no locks, no heartbeats. Put the routes
dir on NFS and run this script on several servers; they self-coordinate.

For each tour ID it fetches metadata, builds a .gpx from the track coordinates,
and counts likes/comments. Everything is written under ./routes/.

Komoot enforces permissions on the API: private tours return HTTP 403, so we skip
them; non-existent IDs return 404. Recorded activities have no surface data, so by
default we snap their track to the road network to derive surfaces on the fly
(disable with KOMOOT_MATCH_SURFACES=0).

Roles:
  (default)   crawler — claim/process/finish blocks.
  --merge     ALSO run a periodic merger pass: fold index parts into index.csv,
              record done blocks in .completed, shard settled per-route files into
              part_N/ subdirs, prune old parts, sweep dead claims. Run exactly ONE
              merger (your "main" worker).
  --merge-only  DON'T crawl: just loop the merger pass (merge + shard) until Ctrl+C.
  --threads N process N ids of a block concurrently (I/O-bound; default 1).
  --reset     wipe coordination state + index and exit.

No third-party dependencies - stdlib only.
"""

import argparse
import csv
import glob
import json
import os
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import csv_maxfield  # noqa: F401  raises csv.field_size_limit to the platform max
import komoot_archive

# ---------------------------------------------------------------- config
API_BASE = "https://api.komoot.de/v007"
ROUTES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "routes")
START_ID = int(os.environ.get("KOMOOT_START_ID", "1000000000"))   # first id to crawl
MAX_ID = os.environ.get("KOMOOT_MAX_ID")                 # optional upper bound
MAX_ID = int(MAX_ID) if MAX_ID not in (None, "") else None
DELAY_MS = float(os.environ.get("KOMOOT_DELAY", "100"))  # per-id sleep in ms, be polite
REQUEST_TIMEOUT = 30
MAX_RETRIES = 3
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"

# --- parallel coordination ---
BLOCK_SIZE = int(os.environ.get("KOMOOT_BLOCK_SIZE", "1000"))
CLAIM_TIMEOUT = float(os.environ.get("KOMOOT_CLAIM_TIMEOUT", "86400"))   # 24h
IDLE_SLEEP = float(os.environ.get("KOMOOT_IDLE_SLEEP", "30"))
MERGE_EVERY = float(os.environ.get("KOMOOT_MERGE_EVERY", "300"))
PART_PRUNE_MARGIN = float(os.environ.get("KOMOOT_PART_PRUNE_MARGIN", "600"))
COMPLETED_REFRESH = float(os.environ.get("KOMOOT_COMPLETED_REFRESH", "60"))
THREADS = int(os.environ.get("KOMOOT_THREADS", "1"))

# When merging, fold the flat per-route .json/.gpx files into part_N/ subdirs so
# routes/ never accumulates hundreds of thousands of files in one directory.
SHARD_SIZE = int(os.environ.get("KOMOOT_SHARD_SIZE", "100000"))   # routes per part_ dir
SHARD_PREFIX = "part_"

# Recorded activities have no surface data. When enabled (default), we snap their
# GPS track to the road network via Komoot's routing engine to derive surfaces.
MATCH_SURFACES = os.environ.get("KOMOOT_MATCH_SURFACES", "1") != "0"
ROUTING_IMPORT_URL = "https://routing-api.routing.komoot.net/v2/import/tour"
MATCH_MAX_WAYPOINTS = 1500
ROUTING_SPORTS = {
    "touringbicycle", "mtb", "mtb_easy", "mtb_advanced", "racebike",
    "e_touringbicycle", "e_mountainbike", "e_racebike", "e_mtb",
    "jogging", "hike", "mountaineering", "nordic_walking", "downhillbike",
}

CLAIMS_DIR = os.path.join(ROUTES_DIR, ".claims")
PARTS_DIR = os.path.join(ROUTES_DIR, "index_parts")
COMPLETED_FILE = os.path.join(ROUTES_DIR, ".completed")
INDEX_CSV = os.path.join(ROUTES_DIR, "index.csv")
# per-part index rows (part_N.csv) + rows of routes still loose in routes/ (loose.csv);
# index.csv is their concatenation. Deleting this dir makes the merge recompute all.
INDEX_CACHE_DIR = os.path.join(ROUTES_DIR, "index_cache")
# seconds of part archiving per merge pass; the rest of the pass (sharding,
# .completed, prune) must still run regularly while the backlog is archived
ARCHIVE_BUDGET = float(os.environ.get("KOMOOT_ARCHIVE_BUDGET", "3600"))
MERGE_LOCK = os.path.join(ROUTES_DIR, ".merge.lock")

WORKER = f"{socket.gethostname()}:{os.getpid()}"

# komoot "sport" -> coarse activity category we use for routing tests
SPORT_CATEGORY = {
    "jogging": "run",
    "hike": "walk",
    "mountaineering": "walk",
    "nordic_walking": "walk",
    "touringbicycle": "bike",
    "mtb": "bike",
    "mtb_easy": "bike",
    "mtb_advanced": "bike",
    "racebike": "bike",
    "e_touringbicycle": "bike",
    "e_mountainbike": "bike",
    "e_racebike": "bike",
    "e_mtb": "bike",
    "downhillbike": "bike",
}

CSV_FIELDS = [
    "id", "name", "type", "status", "sport", "category",
    "distance_m", "duration_s", "elevation_up_m", "elevation_down_m",
    "likes", "comments", "popularity",
    "difficulty", "start_lat", "start_lng", "date",
    "end_lat", "end_lng", "paved_pct", "unpaved_pct",
]

# Komoot surface elements ("sf#...") grouped into paved vs unpaved.
PAVED = {"asphalt", "paved", "concrete", "paving_stones", "cobblestone"}
UNPAVED = {"unpaved", "gravel", "compacted", "ground", "nature",
           "sand", "alpine", "alpine_difficult"}

_stop = False
_failed_parts = set()      # parts whose archiving failed in this process
_rate_limited = 0          # count of HTTP 429s seen (any 429 => back off)
_rate_lock = threading.Lock()


def _handle_sigint(signum, frame):
    global _stop
    if _stop:
        # second Ctrl+C / signal -> force quit immediately
        print("\n[!!] Force quit.")
        os._exit(1)
    _stop = True
    print("\n[!] Stop requested - draining in-flight ids, then exiting "
          "(Ctrl+C again to force).")


signal.signal(signal.SIGINT, _handle_sigint)
signal.signal(signal.SIGTERM, _handle_sigint)


def log(msg):
    print(f"[{WORKER}] {msg}", flush=True)


# ---------------------------------------------------------------- http
def fetch(url):
    """GET a URL. Returns (status_code, parsed_json_or_None).

    status_code is the HTTP status (200/403/404/...) or 0 on a hard network
    failure after retries. HTTP 429 (rate limited) is counted globally and
    logged loudly - even one means we should back off.
    """
    global _rate_limited
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/hal+json,application/json,*/*",
    })
    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                body = resp.read().decode("utf-8", "replace")
                try:
                    return resp.status, json.loads(body)
                except json.JSONDecodeError:
                    return resp.status, None
        except urllib.error.HTTPError as e:
            if e.code == 429:
                with _rate_lock:
                    _rate_limited += 1
                log(f"[429] RATE LIMITED on {url} (attempt {attempt})")
                last_err = e
            elif e.code in (403, 404, 401, 410):
                # meaningful answers, not errors to retry
                return e.code, None
            else:
                last_err = e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last_err = e
        if attempt < MAX_RETRIES:
            time.sleep(2 * attempt)
    log(f"[net] giving up on {url}: {last_err}")
    return 0, None


# ---------------------------------------------------------------- gpx
def build_gpx(tour, coordinates):
    """Build a GPX 1.1 track string from komoot coordinate items."""
    name = (tour.get("name") or f"komoot-{tour['id']}").replace("]]>", "")
    base_time = None
    if tour.get("type") == "tour_recorded" and tour.get("date"):
        base_time = _parse_dt(tour["date"])
        if base_time is not None and base_time.year < 2000:
            base_time = None

    pts = []
    for c in coordinates:
        lat, lng = c.get("lat"), c.get("lng")
        if lat is None or lng is None:
            continue
        seg = [f'<trkpt lat="{lat:.7f}" lon="{lng:.7f}">']
        if c.get("alt") is not None:
            seg.append(f"<ele>{c['alt']:.1f}</ele>")
        if base_time is not None and c.get("t") is not None:
            try:
                ts = base_time + timedelta(milliseconds=c["t"])
                seg.append(f"<time>{ts.strftime('%Y-%m-%dT%H:%M:%SZ')}</time>")
            except (OverflowError, OSError, ValueError):
                pass
        seg.append("</trkpt>")
        pts.append("".join(seg))

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="download_komoot.py" '
        'xmlns="http://www.topografix.com/GPX/1/1">\n'
        f"  <metadata><name>{_xml_escape(name)}</name>"
        f"<link href=\"https://www.komoot.com/tour/{tour['id']}\"/></metadata>\n"
        f"  <trk><name>{_xml_escape(name)}</name>"
        f"<type>{tour.get('sport', '')}</type>\n"
        "    <trkseg>\n      "
        + "\n      ".join(pts)
        + "\n    </trkseg>\n  </trk>\n</gpx>\n"
    )


def _xml_escape(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;")
             .replace(">", "&gt;").replace('"', "&quot;"))


def _parse_dt(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


# ---------------------------------------------------------------- counts
def count_total(url):
    """Return page.totalElements for a paginated komoot collection, or None."""
    status, data = fetch(url)
    if status == 200 and isinstance(data, dict):
        return data.get("page", {}).get("totalElements")
    return None


# ---------------------------------------------------------------- surface match
def _downsample(items, cap):
    if len(items) <= cap:
        return items
    step = len(items) / cap
    return [items[int(i * step)] for i in range(cap)]


def match_surfaces(coordinates, sport):
    """Snap a recorded track to the road network; return (surfaces, way_types)
    item lists, or (None, None) on failure."""
    pts = _downsample(coordinates, MATCH_MAX_WAYPOINTS)
    if len(pts) < 2:
        return None, None
    sport = sport if sport in ROUTING_SPORTS else "touringbicycle"
    items = [{"lat": c["lat"], "lng": c["lng"], "alt": c.get("alt", 0)}
             for c in pts]
    body = {
        "type": "tour_planned",
        "sport": sport,
        "date": "2024-01-01T00:00:00.000Z",
        "source": json.dumps({"api": "de.komoot.webapp", "type": "tour_planned"}),
        "_embedded": {"coordinates": {"items": items}},
    }
    url = f"{ROUTING_IMPORT_URL}?sport={sport}&_embedded=way_types,surfaces"
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(),
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/hal+json,application/json,*/*",
            "Content-Type": "application/json",
            "Origin": "https://www.komoot.com",
            "Referer": "https://www.komoot.com/",
        }, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            data = json.loads(resp.read().decode())
    except (urllib.error.HTTPError, urllib.error.URLError,
            TimeoutError, ConnectionError, json.JSONDecodeError):
        return None, None
    matched = (data.get("_embedded") or {}).get("matched") or {}
    emb = matched.get("_embedded") or {}

    def items_of(key):
        v = emb.get(key)
        return v.get("items") if isinstance(v, dict) else v

    return items_of("surfaces"), items_of("way_types")


# ---------------------------------------------------------------- per tour
def surface_breakdown(surfaces):
    """Return (paved_fraction_pct, unpaved_fraction_pct) weighted by segment
    length (index span), or None if no usable surface data."""
    if not surfaces:
        return None
    paved = unpaved = total = 0
    for it in surfaces:
        elem = (it.get("element") or "").split("#")[-1]
        span = max(0, (it.get("to", 0) - it.get("from", 0)))
        if span == 0:
            span = 1  # count zero-length segments minimally so they're not lost
        total += span
        if elem in PAVED:
            paved += span
        elif elem in UNPAVED:
            unpaved += span
        # unknown surfaces count toward total only (neither paved nor unpaved)
    if total == 0:
        return None
    return 100.0 * paved / total, 100.0 * unpaved / total


def _last_coord(coordinates):
    """Last track point (lat, lng) as written to the .gpx (%.7f), or None."""
    for c in reversed(coordinates or []):
        if c.get("lat") is not None and c.get("lng") is not None:
            return float(f"{c['lat']:.7f}"), float(f"{c['lng']:.7f}")
    return None


def build_record(tour_id, tour, likes, comments, end=None, surfaces=None):
    """Build the CSV index record from a tour dict (+ like/comment counts).

    end = last track point (lat, lng) or None; surfaces = komoot surface items.
    Shared by process_tour (live download), the skip path and the merge (both
    re-derived from a saved {id}.json), so a route always gets the same row.
    """
    sport = tour.get("sport", "")
    sp = tour.get("start_point") or {}
    bd = surface_breakdown(surfaces)
    return {
        "id": tour_id,
        "name": tour.get("name", ""),
        "type": tour.get("type", ""),
        "status": tour.get("status", ""),
        "sport": sport,
        "category": SPORT_CATEGORY.get(sport, "other"),
        "distance_m": round(tour.get("distance", 0) or 0, 1),
        "duration_s": tour.get("duration"),
        "elevation_up_m": round(tour.get("elevation_up", 0) or 0, 1),
        "elevation_down_m": round(tour.get("elevation_down", 0) or 0, 1),
        "likes": likes,
        "comments": comments,
        "popularity": (likes or 0) + (comments or 0),
        "difficulty": (tour.get("difficulty") or {}).get("grade"),
        "start_lat": sp.get("lat"),
        "start_lng": sp.get("lng"),
        "date": tour.get("date"),
        "end_lat": end[0] if end else None,
        "end_lng": end[1] if end else None,
        "paved_pct": round(bd[0], 1) if bd else None,
        "unpaved_pct": round(bd[1], 1) if bd else None,
    }


def row_from_json(tour_id, data, end):
    """Index record from saved {id}.json bytes + last GPX point, or None."""
    try:
        raw = json.loads(data)
    except ValueError:
        return None
    tour = raw.get("tour") if isinstance(raw, dict) else None
    if not tour:
        return None
    return build_record(tour_id, tour, raw.get("likes"), raw.get("comments"),
                        end=end, surfaces=raw.get("surfaces"))


def record_from_saved(tour_id, jpath):
    """Re-derive the index record from a previously saved {id}.json, or None."""
    try:
        with open(jpath, "rb") as f:
            data = f.read()
    except OSError:
        return None
    end = komoot_archive.gpx_file_end(jpath[:-len(".json")] + ".gpx")
    return row_from_json(tour_id, data, end)


def process_tour(tour_id):
    """Returns {'result': 'downloaded'|'private'|'missing'|'error', ...}."""
    status, tour = fetch(f"{API_BASE}/tours/{tour_id}")

    if status == 404:
        return {"result": "missing"}
    if status in (403, 401):
        return {"result": "private"}
    if status != 200 or not tour:
        return {"result": "error"}

    sport = tour.get("sport", "")
    likes = count_total(f"{API_BASE}/activities/{tour_id}/likes/")
    comments = count_total(f"{API_BASE}/activities/{tour_id}/comments/")

    _, coords_doc = fetch(f"{API_BASE}/tours/{tour_id}/coordinates")
    coordinates = (coords_doc or {}).get("items", []) if coords_doc else []
    if coordinates:
        gpx = build_gpx(tour, coordinates)
        _atomic_write(os.path.join(ROUTES_DIR, f"{tour_id}.gpx"), gpx)

    raw = {"tour": tour, "likes": likes, "comments": comments,
           "has_track": bool(coordinates)}

    if tour.get("type") == "tour_planned":
        _, st = fetch(f"{API_BASE}/tours/{tour_id}/surfaces")
        _, wt = fetch(f"{API_BASE}/tours/{tour_id}/way_types")
        raw["surfaces"] = (st or {}).get("items")
        raw["way_types"] = (wt or {}).get("items")
        raw["surfaces_source"] = "native"

    if MATCH_SURFACES and not raw.get("surfaces") and coordinates:
        surfaces, way_types = match_surfaces(coordinates, sport)
        raw["surfaces_source"] = "matched"
        if surfaces:
            raw["surfaces"] = surfaces
            if way_types and not raw.get("way_types"):
                raw["way_types"] = way_types
        matched = bool(surfaces)

    record = build_record(tour_id, tour, likes, comments,
                          end=_last_coord(coordinates), surfaces=raw.get("surfaces"))
    if raw.get("surfaces_source") == "matched":
        record["matched_surface"] = matched

    # json is written LAST and atomically: its presence == "id fully done".
    _atomic_write(os.path.join(ROUTES_DIR, f"{tour_id}.json"),
                  json.dumps(raw, indent=2, ensure_ascii=False))

    return {"result": "downloaded", "record": record}


# ---------------------------------------------------------------- atomic io
def _atomic_write(path, text):
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", newline="") as f:
        f.write(text)
    os.replace(tmp, path)


# ---------------------------------------------------------------- block paths
def claim_path(b):
    return os.path.join(CLAIMS_DIR, f"{b:08d}.claim")


def part_path(b):
    return os.path.join(PARTS_DIR, f"{b:08d}.csv")


def block_ids(b):
    lo = b * BLOCK_SIZE
    hi = lo + BLOCK_SIZE - 1
    lo = max(lo, START_ID)
    if MAX_ID is not None:
        hi = min(hi, MAX_ID)
    return range(lo, hi + 1)


def last_block():
    if MAX_ID is None:
        return None
    return MAX_ID // BLOCK_SIZE


# ---------------------------------------------------------------- .completed
def read_completed():
    """Return a list of (start, end) inclusive block ranges."""
    try:
        with open(COMPLETED_FILE) as f:
            text = f.read().strip()
    except OSError:
        return []
    ranges = []
    for tok in text.split(","):
        tok = tok.strip()
        if not tok:
            continue
        if "-" in tok:
            s, e = tok.split("-", 1)
            ranges.append((int(s), int(e)))
        else:
            ranges.append((int(tok), int(tok)))
    return ranges


def completed_contains(ranges, b):
    for s, e in ranges:
        if s <= b <= e:
            return True
    return False


def add_blocks(ranges, blocks):
    nums = set()
    for s, e in ranges:
        nums.update(range(s, e + 1))
    nums.update(blocks)
    out = []
    for n in sorted(nums):
        if out and n == out[-1][1] + 1:
            out[-1] = (out[-1][0], n)
        else:
            out.append((n, n))
    return out


def write_completed(ranges):
    text = ",".join(f"{s}-{e}" if s != e else f"{s}" for s, e in ranges)
    _atomic_write(COMPLETED_FILE, text)


# ---------------------------------------------------------------- claiming
class Crawler:
    def __init__(self):
        self.frontier = START_ID // BLOCK_SIZE
        self.completed = read_completed()
        self.completed_ts = time.time()
        self.blocks_done = 0
        self.counts = {"downloaded": 0, "private": 0, "missing": 0, "error": 0}

    def refresh_completed(self):
        if time.time() - self.completed_ts >= COMPLETED_REFRESH:
            self.completed = read_completed()
            self.completed_ts = time.time()

    def is_done(self, b):
        if os.path.exists(part_path(b)):
            # opportunistically sweep a stray claim for an already-done block
            cp = claim_path(b)
            if os.path.exists(cp):
                try:
                    os.remove(cp)
                except OSError:
                    pass
            return True
        return completed_contains(self.completed, b)

    def acquire(self):
        """Claim and return the lowest free block number, or None if exhausted."""
        self.refresh_completed()
        end = last_block()
        # advance the persistent frontier over blocks that are fully done
        while end is None or self.frontier <= end:
            if self.is_done(self.frontier):
                self.frontier += 1
                continue
            break
        else:
            return None  # bounded crawl, everything below MAX_ID is done

        scan = self.frontier
        while not _stop:
            if end is not None and scan > end:
                return None
            if self.is_done(scan):
                scan += 1
                continue
            cp = claim_path(scan)
            if os.path.exists(cp):
                try:
                    age = time.time() - os.stat(cp).st_mtime
                except OSError:
                    continue  # vanished; recheck same block
                if age >= CLAIM_TIMEOUT:
                    self._reclaim(scan)
                    log(f"reclaimed stale block {scan}")
                    return scan
                scan += 1  # owned by a live worker; look further ahead
                continue
            # free: try to reserve it atomically
            try:
                fd = os.open(cp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                scan += 1  # lost the race
                continue
            with os.fdopen(fd, "w") as f:
                json.dump({"worker": WORKER, "claimed_at": time.time()}, f)
            return scan
        return None

    def _reclaim(self, b):
        try:
            os.utime(claim_path(b), None)  # reset the 24h window to ours
        except OSError:
            pass

    def finish(self, b, records):
        part = part_path(b)
        tmp = f"{part}.tmp.{os.getpid()}"
        with open(tmp, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            w.writeheader()
            for r in records:
                w.writerow({k: r.get(k) for k in CSV_FIELDS})
        os.replace(tmp, part)            # part exists => block is done
        try:
            os.remove(claim_path(b))     # then drop our claim
        except OSError:
            pass
        self.blocks_done += 1


# ---------------------------------------------------------------- block work
def handle_id(tour_id):
    """Process one id. Returns (result, record_or_None).

    If the id was already downloaded ({id}.json present), skip the network and
    re-derive its index record from disk so a reclaimed/re-run block keeps its
    index rows.
    """
    if _stop:                       # stop fast: queued ids return immediately
        return "stopped", None
    jpath = os.path.join(ROUTES_DIR, f"{tour_id}.json")
    if os.path.exists(jpath):
        return "skipped", record_from_saved(tour_id, jpath)
    outcome = process_tour(tour_id)
    if DELAY_MS and not _stop:
        time.sleep(DELAY_MS / 1000.0)
    return outcome["result"], outcome.get("record")


def process_block(b, pool, crawler):
    """Process every id in block b (concurrently if pool given). Returns records."""
    records = []
    ids = [i for i in block_ids(b)]
    if pool is not None:
        futures = {pool.submit(handle_id, i): i for i in ids}
        for fut in as_completed(futures):
            res, rec = fut.result()
            crawler.counts[res] = crawler.counts.get(res, 0) + 1
            if rec:
                records.append(rec)
            if _stop:
                break  # stop draining; queued ids short-circuit, pool is cancelled
    else:
        for i in ids:
            if _stop:
                break
            res, rec = handle_id(i)
            crawler.counts[res] = crawler.counts.get(res, 0) + 1
            if rec:
                records.append(rec)
    return records


# ---------------------------------------------------------------- sharding
def _count_json(d):
    """Count *.json directly in dir d (bounded: a shard holds <= SHARD_SIZE)."""
    n = 0
    try:
        with os.scandir(d) as it:
            for e in it:
                if e.name.endswith(".json"):
                    n += 1
    except FileNotFoundError:
        pass
    return n


def _part_dir(n):
    return os.path.join(ROUTES_DIR, f"{SHARD_PREFIX}{n}")


def _part_exists(n):
    """A part is a part_N/ folder, or its archive once the folder was deleted."""
    d = _part_dir(n)
    return os.path.isdir(d) or komoot_archive.is_archived(d)


def _highest_shard():
    """Highest existing part_N, found by probing (no routes/ listing); -1 if none.

    Shards are created contiguously from part_0, so an exponential+binary search
    pins the top with ~log2(N) stat calls instead of scanning millions of files.
    """
    if not _part_exists(0):
        return -1
    lo, hi = 0, 1
    while _part_exists(hi):
        lo, hi = hi, hi * 2
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if _part_exists(mid):
            lo = mid
        else:
            hi = mid
    return lo


def _settled(completed, tid):
    """Is this route safe to shard? A block in `completed` is done and never
    reprocessed. With no .completed yet (fresh/reset state) we fall back to "index
    == START_ID": everything from START_ID up is treated as settled so an existing
    flat routes/ can be bulk-sharded."""
    if completed:
        return completed_contains(completed, tid // BLOCK_SIZE)
    return tid >= START_ID


def _gather_settled(completed, need):
    """Stream routes/ and return up to `need` settled {id}.json ids, stopping as
    soon as we have `need`. os.scandir streams entries (like `ls -f` in
    fetch_routes.sh), so a full batch is found after reading ~need entries, never
    the whole directory. Ignores .gpx, in-flight ".tmp.*", and subdirs."""
    ids = []
    with os.scandir(ROUTES_DIR) as it:
        for e in it:
            name = e.name
            if not name.endswith(".json"):
                continue
            stem = name[:-len(".json")]
            if stem.isdigit() and _settled(completed, int(stem)):
                ids.append(int(stem))
                if len(ids) >= need:
                    break
    return ids


def shard_settled_files(completed):
    """Fold settled per-route .json/.gpx into part_N/ subdirs, one BLOCK_SIZE batch
    per move, opening a new part_N once the current one holds SHARD_SIZE routes.

    Scales to millions of flat files without ever listing routes/ in full:
      - the current part_N is located by probing part existence, not a dir scan;
      - each batch is gathered by streaming os.scandir with an early break after
        BLOCK_SIZE settled ids (the `ls -f | head` trick from fetch_routes.sh);
      - a batch moves only when it is a *full* BLOCK_SIZE, so counts stay
        block-aligned; a smaller remainder stays flat until it grows.
    Moved files vanish from the flat listing, so successive batches - and later
    passes - resume on their own with no persisted cursor. Interruptible between
    batches via the stop flag, so a long bulk migration can be stopped and resumed.
    """
    cur = _highest_shard()
    if cur < 0:
        cur, count = 0, 0
    else:
        top = _part_dir(cur)
        count = _count_json(top) if os.path.isdir(top) else SHARD_SIZE  # archived = full
        if count >= SHARD_SIZE:               # highest part already full -> next one
            cur, count = cur + 1, 0

    moved = 0
    while not _stop:
        ids = _gather_settled(completed, BLOCK_SIZE)
        if len(ids) < BLOCK_SIZE:             # not a whole batch -> leave flat, wait
            break
        cur_dir = os.path.join(ROUTES_DIR, f"{SHARD_PREFIX}{cur}")
        os.makedirs(cur_dir, exist_ok=True)
        for tid in ids:
            if count >= SHARD_SIZE:           # current part full -> open the next
                cur += 1
                cur_dir = os.path.join(ROUTES_DIR, f"{SHARD_PREFIX}{cur}")
                os.makedirs(cur_dir, exist_ok=True)
                count = 0
            try:                              # move gpx (if any), then json
                os.replace(os.path.join(ROUTES_DIR, f"{tid}.gpx"),
                           os.path.join(cur_dir, f"{tid}.gpx"))
            except FileNotFoundError:
                pass
            os.replace(os.path.join(ROUTES_DIR, f"{tid}.json"),
                       os.path.join(cur_dir, f"{tid}.json"))
            count += 1
            moved += 1
        log(f"shard: +{len(ids)} routes -> {SHARD_PREFIX}{cur} ({count}/{SHARD_SIZE})")

    return moved


# ---------------------------------------------------------------- index cache
class _IdSet:
    """Seen-ids bitmap (ids are < ~2e9 -> at most ~250 MB, vs GBs for a set)."""

    def __init__(self):
        self.bits = bytearray()

    def add(self, i):
        """Mark i; False if it was already marked."""
        byte, bit = i >> 3, 1 << (i & 7)
        if byte >= len(self.bits):
            self.bits.extend(bytes(byte - len(self.bits) + (1 << 20)))
        if self.bits[byte] & bit:
            return False
        self.bits[byte] |= bit
        return True


def _cache_path(name):
    return os.path.join(INDEX_CACHE_DIR, f"{name}.csv")


def _cache_ok(path):
    """A cache file exists and has the current CSV_FIELDS header."""
    try:
        with open(path, newline="") as f:
            return next(csv.reader(f), None) == CSV_FIELDS
    except OSError:
        return False


def _read_cache(path):
    with open(path, newline="") as f:
        return {int(r["id"]): r for r in csv.DictReader(f)}


def _write_rows(path, rows):
    """Write index rows sorted by id, atomically."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in sorted(rows, key=lambda r: int(r["id"])):
            w.writerow(r)
    os.replace(tmp, path)


def _update_part(n, top):
    """Bring index_cache/part_N.csv up to date; archive the part if it is full.
    -> "changed", "same" or "stopped"."""
    d = _part_dir(n)
    cache = _cache_path(f"{SHARD_PREFIX}{n}")
    status = None
    if n < top and n not in _failed_parts and os.path.isdir(d):
        # a cache from the part's live days must not outlive a cut run after the
        # folder is deleted: without it the next pass rebuilds from the archive
        try:
            os.remove(cache)
        except FileNotFoundError:
            pass
        try:
            status, rows = komoot_archive.archive_part(d, row_from_json, lambda: _stop)
        except Exception as e:
            if _stop:                      # Ctrl+C / SIGTERM killed xz or workers
                return "stopped"
            log(f"[!] archive {SHARD_PREFIX}{n} failed, skipped until restart: {e}")
            _failed_parts.add(n)
            status = "failed"
        if status == "stopped":
            return "stopped"
        if status == "archived":
            _write_rows(cache, rows)
            return "changed"
    if komoot_archive.is_archived(d):
        # resumed / failed while deleting: the archive is the complete source
        if status in ("resumed", "failed") or not _cache_ok(cache):
            _write_rows(cache, komoot_archive.rows_from_archive(d, row_from_json))
            return "changed"
        return "same"
    if os.path.isdir(d):
        # live part, or a full part whose archiving failed: top up from the folder
        old = _read_cache(cache) if _cache_ok(cache) else {}
        js, gp, _ = komoot_archive.list_part(d)
        kept = [r for i, r in old.items() if i in js]
        new = komoot_archive.rows_from_folder(d, row_from_json, skip_ids=set(old),
                                              listing=(js, gp))
        if not new and len(kept) == len(old) and _cache_ok(cache):
            return "same"
        _write_rows(cache, kept + new)
        return "changed"
    return "same"


def update_part_caches(only=None, budget=None):
    """Archive every full part (all but the highest) and keep a per-part index
    cache. only = optional set of part numbers; budget = seconds after which no
    new part is started. -> (cache changed, parts left for the next pass)."""
    top = _highest_shard()
    changed = False
    t0 = time.time()
    for n in range(top + 1):
        if _stop:
            break
        if only is not None and n not in only:
            continue
        try:
            res = _update_part(n, top)
        except Exception as e:      # one bad part must not block the others
            log(f"[!] {SHARD_PREFIX}{n}: index cache not updated: {e}")
            if n < top:             # the live part is retried every pass
                _failed_parts.add(n)
            continue
        if res == "stopped":
            break
        changed |= res == "changed"
        # every pass finishes at least one part; parts already done cost nothing
        if res == "changed" and budget is not None and time.time() - t0 > budget \
                and n < top:
            return changed, True
    return changed, False


def _loose_json_ids():
    ids = set()
    with os.scandir(ROUTES_DIR) as it:
        for e in it:
            if e.name.endswith(".json") and e.name[:-5].isdigit():
                ids.add(int(e.name[:-5]))
    return ids


def update_loose_cache():
    """index_cache/loose.csv = rows of routes still loose in routes/ (not in a part)."""
    cache = _cache_path("loose")
    old = _read_cache(cache) if _cache_ok(cache) else {}
    loose = _loose_json_ids()
    rows = {i: r for i, r in old.items() if i in loose}
    for i in loose - set(old):
        rec = record_from_saved(i, os.path.join(ROUTES_DIR, f"{i}.json"))
        if rec:
            rows[i] = rec
    if set(rows) == set(old) and os.path.exists(cache):
        return False
    _write_rows(cache, rows.values())
    return True


def write_index():
    """index.csv = loose rows, then part caches from the newest part down; for an
    id saved more than once the newest copy wins."""
    seen = _IdSet()
    total = dups = 0
    tmp = f"{INDEX_CSV}.tmp.{os.getpid()}"
    names = ["loose"] + [f"{SHARD_PREFIX}{n}" for n in range(_highest_shard(), -1, -1)]
    with open(tmp, "w", newline="") as out:
        w = csv.writer(out)
        w.writerow(CSV_FIELDS)
        for name in names:
            path = _cache_path(name)
            if not _cache_ok(path):
                if name != "loose":
                    log(f"[!] index: no cache for {name}, its routes are missing")
                continue
            with open(path, newline="") as f:
                r = csv.reader(f)
                next(r)
                for row in r:
                    if seen.add(int(row[0])):
                        w.writerow(row)
                        total += 1
                    else:
                        dups += 1
    os.replace(tmp, INDEX_CSV)
    return total, dups


def _index_stale():
    """index.csv is missing or older than one of the caches it is built from
    (survives restarts, unlike a dirty flag kept only for one pass)."""
    try:
        built = os.stat(INDEX_CSV).st_mtime_ns
    except FileNotFoundError:
        return True
    for path in glob.glob(os.path.join(INDEX_CACHE_DIR, "*.csv")):
        try:
            if os.stat(path).st_mtime_ns > built:
                return True
        except FileNotFoundError:
            pass
    return False


def reset_index():
    """Drop index.csv and every per-part cache; the next merge recomputes all.
    Crawl state (.completed, claims, index_parts) and the parts stay."""
    import shutil
    shutil.rmtree(INDEX_CACHE_DIR, ignore_errors=True)
    for f in (INDEX_CSV, os.path.join(ROUTES_DIR, "filter_cache.csv")):
        try:
            os.remove(f)
        except OSError:
            pass
    log("reset-index: removed index.csv, index_cache/ and the old filter_cache.csv")


# ---------------------------------------------------------------- merger
def merge_pass():
    """Record done blocks, shard, archive full parts, rebuild index.csv, prune, sweep.
    -> True if parts are left to archive (run the next pass without waiting)."""
    parts = sorted(glob.glob(os.path.join(PARTS_DIR, "*.csv")))
    completed = read_completed()

    # 1. record finished blocks as done (their routes are on disk as files)
    part_blocks = []
    for p in parts:
        try:
            part_blocks.append(int(os.path.basename(p).split(".")[0]))
        except ValueError:
            continue
    completed = add_blocks(completed, part_blocks)
    write_completed(completed)

    # 2. fold settled per-route files into part_N/ shards
    shard_settled_files(completed)

    # 3. per-part index caches (archiving full parts) + loose routes -> index.csv;
    #    index.csv is rewritten once the archive backlog is done
    changed, more = update_part_caches(budget=ARCHIVE_BUDGET)
    if _stop:
        return False
    changed |= update_loose_cache()
    total = dups = None
    if not more and (changed or _index_stale()):
        total, dups = write_index()

    # 4. prune parts whose block is recorded AND that are old enough for
    #    .completed to have propagated to every crawler
    now = time.time()
    pruned = 0
    for p in parts:
        try:
            b = int(os.path.basename(p).split(".")[0])
        except ValueError:
            continue
        if completed_contains(completed, b):
            try:
                if now - os.stat(p).st_mtime >= PART_PRUNE_MARGIN:
                    os.remove(p)
                    pruned += 1
            except OSError:
                pass

    # 5. sweep claims older than the reclaim timeout
    swept = 0
    for c in glob.glob(os.path.join(CLAIMS_DIR, "*.claim")):
        try:
            if now - os.stat(c).st_mtime >= CLAIM_TIMEOUT:
                os.remove(c)
                swept += 1
        except OSError:
            pass

    if more:
        idx = "waits for the archive backlog"
    else:
        idx = "unchanged" if total is None else f"{total} rows ({dups} duplicate ids skipped)"
    log(f"merge: {len(part_blocks)} blocks done, index.csv {idx}, "
        f"pruned {pruned}, swept {swept} claims")
    return more


def merger_loop():
    """Background thread for the --merge worker."""
    more = False
    while not _stop:
        for _ in range(0 if more else int(max(1, MERGE_EVERY))):
            if _stop:
                break
            time.sleep(1)
        try:
            more = merge_pass()
        except Exception as e:  # never let the merger kill the worker
            log(f"merge error: {e}")
            more = False


# ---------------------------------------------------------------- reset
def reset():
    import shutil
    for d in (CLAIMS_DIR, PARTS_DIR, INDEX_CACHE_DIR):
        shutil.rmtree(d, ignore_errors=True)
    for f in (COMPLETED_FILE, INDEX_CSV, MERGE_LOCK):
        try:
            os.remove(f)
        except OSError:
            pass
    log("reset: cleared .claims/, index_parts/, .completed, index.csv")


# ---------------------------------------------------------------- merge lock
def _take_merge_lock():
    """Defensive guard so only one merger runs; warn (don't fail) if held."""
    try:
        fd = os.open(MERGE_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, WORKER.encode())
        os.close(fd)
    except FileExistsError:
        log(f"[warn] {MERGE_LOCK} exists - another merger may be running")


def _drop_merge_lock():
    try:
        os.remove(MERGE_LOCK)
    except OSError:
        pass


# ---------------------------------------------------------------- main
def main():
    global DELAY_MS
    ap = argparse.ArgumentParser(description="Parallel NFS-safe Komoot crawler")
    ap.add_argument("--merge", action="store_true",
                    help="also run the periodic merger (run exactly one)")
    ap.add_argument("--merge-once", action="store_true",
                    help="run a single merge/prune/sweep pass and exit (final reconcile)")
    ap.add_argument("--merge-only", action="store_true",
                    help="don't crawl: loop the merger pass (merge+shard) until stopped")
    ap.add_argument("--threads", type=int, default=THREADS,
                    help="ids processed concurrently per block (default 1)")
    ap.add_argument("--delay", type=float, default=DELAY_MS, metavar="MS",
                    help="per-id politeness sleep in MILLISECONDS (default from "
                         "KOMOOT_DELAY, 100); 0 = no delay")
    ap.add_argument("--reset", action="store_true",
                    help="wipe coordination state + index, then exit")
    ap.add_argument("--reset-index", action="store_true",
                    help="drop index.csv + index_cache/ (next merge recomputes them "
                         "from parts and archives); crawl state stays")
    ap.add_argument("--archive-parts", metavar="A-B",
                    help="only archive/cache parts A..B (never the highest), "
                         "no index.csv write, then exit")
    args = ap.parse_args()
    DELAY_MS = args.delay

    os.makedirs(ROUTES_DIR, exist_ok=True)
    os.makedirs(CLAIMS_DIR, exist_ok=True)
    os.makedirs(PARTS_DIR, exist_ok=True)

    if args.reset:
        reset()
        return 0

    if args.reset_index:
        reset_index()
        return 0

    if args.archive_parts:
        a, _, b = args.archive_parts.partition("-")
        only = set(range(int(a), int(b or a) + 1))
        _take_merge_lock()
        try:
            update_part_caches(only)
        finally:
            _drop_merge_lock()
        return 0

    if args.merge_once:
        while merge_pass() and not _stop:    # until the archive backlog is done
            pass
        return 0

    if args.merge_only:
        _take_merge_lock()
        log("merge-only: periodic merge/shard, no downloads")
        try:
            more = False
            while not _stop:
                try:
                    more = merge_pass()
                except Exception as e:  # a bad pass must not kill the loop
                    log(f"merge error: {e}")
                    more = False
                for _ in range(0 if more else int(max(1, MERGE_EVERY))):  # interruptible sleep
                    if _stop:
                        break
                    time.sleep(1)
        finally:
            _drop_merge_lock()
        log("merge-only: stopped")
        return 0

    nthreads = max(1, args.threads)
    log(f"start: block_size={BLOCK_SIZE} threads={nthreads} merge={args.merge} "
        f"start_id={START_ID} max_id={MAX_ID} delay={DELAY_MS}ms")

    merger_thread = None
    if args.merge:
        _take_merge_lock()
        merger_thread = threading.Thread(target=merger_loop, daemon=True)
        merger_thread.start()
        log("merger thread started")

    crawler = Crawler()
    pool = ThreadPoolExecutor(max_workers=nthreads) if nthreads > 1 else None

    try:
        while not _stop:
            b = crawler.acquire()
            if b is None:
                if last_block() is not None:
                    log("all blocks done - idle")
                time.sleep(IDLE_SLEEP)
                if last_block() is not None and crawler.acquire() is None:
                    break  # bounded crawl complete
                continue
            ids = block_ids(b)
            log(f"block {b} (ids {ids.start}-{ids.stop - 1}) ...")
            records = process_block(b, pool, crawler)
            if _stop:
                log(f"interrupted during block {b}; leaving claim for reclaim")
                break
            crawler.finish(b, records)
            c = crawler.counts
            log(f"block {b} done: {len(records)} saved "
                f"(dl={c['downloaded']} priv={c['private']} miss={c['missing']} "
                f"err={c['error']}) rate429={_rate_limited}")
    finally:
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
        if args.merge:
            try:
                merge_pass()  # final merge so results land before exit
            except Exception as e:
                log(f"final merge error: {e}")
            _drop_merge_lock()

    c = crawler.counts
    log(f"exit: blocks_done={crawler.blocks_done} downloaded={c['downloaded']} "
        f"private={c['private']} missing={c['missing']} error={c['error']} "
        f"rate429={_rate_limited}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
