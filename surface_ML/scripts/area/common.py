""" Shared pieces of the area pipeline (extract_roads.py -> download.py -> predict.py).

    Work unit = one map tile ("unit tile", named x_y_z). areas.txt tiles at z <= 9 are split into their
    z9 children (z9 is how overpass_graph_tile stores roads); tiles at z > 9 are cut out of their z9 parent.
    A way belongs to the one unit tile that holds its midpoint, so a way is never in two tiles.

    Every stage writes files through .tmp + rename and finishes a tile by writing its .done marker last,
    so a stopped or killed run never leaves something that looks finished but is not.
"""
import fcntl
import json
import logging
import math

import numpy as np
import os
import pathlib
import re
import signal
import sys
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from paths import DATA     # noqa: E402

REPO = pathlib.Path(__file__).resolve().parents[2]
AREAS_FILE = REPO / 'areas.txt'
ROOT = DATA / 'area'                 # durable outputs (HDD): roads, packed imagery, results, logs
ROADS = ROOT / 'roads'
IMAGERY = ROOT / 'imagery'
# Short-lived folders full of small files go on fast storage (NVMe): on the HDD, staging and packing a tile
# was limited to ~35 files/s by seek time. Only one or two tiles' worth lives here at a time.
FAST = pathlib.Path(os.environ.get('SURFACE_ML_FAST', '/home/charm/data/surface_ML_fast'))
STAGING = FAST / 'staging'
WORK = FAST / 'work'
RESULTS = ROOT / 'results'
LOGS = ROOT / 'logs'
STOP_FILE = ROOT / 'STOP'
DB_ZOOM = 9


# ---------------------------------------------------------------- tiles and areas

def tile_bounds(x, y, z):
    """ (west, south, east, north) in degrees """
    n = 2 ** z
    lon = lambda t: t / n * 360 - 180     # noqa: E731
    lat = lambda t: math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * t / n))))     # noqa: E731
    return lon(x), lat(y + 1), lon(x + 1), lat(y)


def lonlat_tile(lon, lat, z):
    n = 2 ** z
    x = int((lon + 180) / 360 * n)
    y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


def name(t):
    return f'{t[0]}_{t[1]}_{t[2]}'


def parse_name(s):
    x, y, z = map(int, s.split('_'))
    return x, y, z


def _rng(s):
    a, _, b = s.partition('-')
    return range(int(a), int(b or a) + 1)


def read_areas(path=AREAS_FILE, only=None):
    """ {area_name: {'tiles': [(x, y, z), ...] unit tiles, 'opts': {...}}}. Lines:
          name  x/y/z [x/y/z ...] [key=value ...]     x and y may be ranges: 301-305/201-203/9
        '#' starts a comment. """
    areas = {}
    for ln in pathlib.Path(path).read_text().splitlines():
        ln = ln.split('#', 1)[0].split()
        if not ln:
            continue
        area, units, opts = ln[0], [], {}
        for tok in ln[1:]:
            if tok.startswith('poly:'):
                opts['poly'] = str(poly_path(tok[5:]))
                units += list(cached_poly_tiles(opts['poly']))
                continue
            if '=' in tok:
                k, v = tok.split('=', 1)
                opts[k] = v
                continue
            m = re.fullmatch(r'([\d-]+)/([\d-]+)/(\d+)', tok)
            if not m:
                raise ValueError(f'{path}: bad tile {tok!r} in area {area}')
            z = int(m[3])
            for x in _rng(m[1]):
                for y in _rng(m[2]):
                    if z >= DB_ZOOM:
                        units.append((x, y, z))
                    else:
                        k = 2 ** (DB_ZOOM - z)
                        units += [(x * k + i, y * k + j, DB_ZOOM) for i in range(k) for j in range(k)]
        if only and area not in only:
            continue
        areas[area] = {'tiles': sorted(set(units)), 'opts': opts}
    if only and set(only) - set(areas):
        raise ValueError(f'unknown area(s) {sorted(set(only) - set(areas))} (commented out in {path}?)')
    return areas


def unit_tiles(areas):
    seen = []
    for a in areas.values():
        seen += [t for t in a['tiles'] if t not in seen]
    return seen


def add_area_args(ap):
    ap.add_argument('--areas', default=str(AREAS_FILE), help='areas file (default: surface_ML/areas.txt)')
    ap.add_argument('--only', nargs='*', help='area names to run (default: every area in the file)')
    ap.add_argument('--tile', nargs='*', help='only these unit tiles, as x_y_z')


def selected_tiles(args):
    tiles = unit_tiles(read_areas(args.areas, args.only))
    if args.tile:
        want = {parse_name(t) for t in args.tile}
        tiles = [t for t in tiles if t in want]
    return tiles


# ---------------------------------------------------------------- polygon areas (osmosis .poly files)

def read_poly(path):
    """ [(ring as (n, 2) array lon/lat, is_hole)] of an osmosis .poly file """
    rings, cur, hole = [], None, False
    lines = pathlib.Path(path).read_text().splitlines()[1:]
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if cur is None:
            if s == 'END':
                break
            cur, hole = [], s.startswith('!')
        elif s == 'END':
            rings.append((np.array(cur, float), hole))
            cur = None
        else:
            cur.append(tuple(map(float, s.split()[:2])))
    return rings


def _in_ring(ring, lon, lat):
    """ even-odd rule; lon/lat may be arrays """
    lon, lat = np.asarray(lon, float)[..., None], np.asarray(lat, float)[..., None]
    x0, y0 = ring[:, 0], ring[:, 1]
    x1, y1 = np.roll(x0, -1), np.roll(y0, -1)
    cross = (y0 > lat) != (y1 > lat)
    with np.errstate(divide='ignore', invalid='ignore'):
        xi = (x1 - x0) * (lat - y0) / (y1 - y0) + x0
    return ((cross & (lon < xi)).sum(-1) % 2) == 1


def in_poly(rings, lon, lat):
    inside = np.zeros(np.shape(lon), bool)
    for ring, hole in rings:
        r = _in_ring(ring, lon, lat)
        inside = inside & ~r if hole else inside | r
    return inside


def poly_tiles(rings, z=DB_ZOOM, grid=6):
    """ unit tiles that the polygon touches: a sample grid point of the tile is inside, or a polygon vertex is
        inside the tile. Also says which tiles are wholly inside (roads there need no point test). """
    allpts = np.concatenate([r for r, _ in rings])
    out = {}
    for ring, hole in rings:
        if hole:
            continue
        (w, s), (e, n) = ring.min(0), ring.max(0)
        x0, y1 = lonlat_tile(w, s, z)
        x1, y0 = lonlat_tile(e, n, z)
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                tw, ts, te, tn = tile_bounds(x, y, z)
                g = (np.arange(grid) + 0.5) / grid
                lo, la = np.meshgrid(tw + g * (te - tw), ts + g * (tn - ts))
                hit = in_poly(rings, lo.ravel(), la.ravel())
                vin = ((allpts[:, 0] >= tw) & (allpts[:, 0] < te) & (allpts[:, 1] > ts) & (allpts[:, 1] <= tn)).any()
                if hit.any() or vin:
                    corners = in_poly(rings, np.array([tw, te, tw, te]), np.array([ts, ts, tn, tn]))
                    out[(x, y, z)] = bool(hit.all() and corners.all() and not vin)
    return out


def cached_poly_tiles(path):
    """ poly_tiles() of a .poly file, cached in ROOT/cache (it takes ~10 s for the US) """
    path = pathlib.Path(path)
    cache = ROOT / 'cache' / f'{path.stem}.{int(path.stat().st_mtime)}.z{DB_ZOOM}.json'
    if cache.exists():
        return {tuple(t): inside for t, inside in json.loads(cache.read_text())}
    out = poly_tiles(read_poly(path))
    write_json(cache, [[list(t), v] for t, v in out.items()])
    return out


def tile_filters(args):
    """ {unit tile: None (keep every road) or [poly paths] (keep roads whose midpoint is in one of them)} """
    out = {}
    for a in read_areas(args.areas, args.only).values():
        p = a['opts'].get('poly')
        inside = cached_poly_tiles(p) if p else {}
        for t in a['tiles']:
            if not p or inside.get(t):     # tile-listed area, or wholly inside the polygon
                out[t] = None
            elif out.get(t, []) is not None:
                out[t] = out.get(t, []) + [p]
    return out


def poly_path(p):
    p = pathlib.Path(p)
    return p if p.is_absolute() else DATA / p


# ---------------------------------------------------------------- logging, stopping, files

def setup_log(stage):
    LOGS.mkdir(parents=True, exist_ok=True)
    path = LOGS / f'{stage}_{time.strftime("%Y%m%d_%H%M%S")}.log'
    fmt = logging.Formatter('%(asctime)s %(levelname)s %(message)s', '%Y-%m-%d %H:%M:%S')
    log = logging.getLogger(stage)
    log.setLevel(logging.INFO)
    for h in (logging.FileHandler(path), logging.StreamHandler(sys.stderr)):
        h.setFormatter(fmt)
        log.addHandler(h)
    log.info('log file %s, argv %s', path, ' '.join(sys.argv))
    return log


class Stopper:
    """ First Ctrl-C / SIGTERM (or creating ROOT/STOP) asks the run to stop: no new work starts, work in
        flight finishes and is saved. A second signal exits at once (still safe: every write is atomic). """

    def __init__(self, log):
        self.log = log
        self.event = threading.Event()
        self._last_check = 0.0
        for s in (signal.SIGINT, signal.SIGTERM):
            signal.signal(s, self._handler)

    def _handler(self, signum, _frame):
        if self.event.is_set():
            self.log.warning('second signal: exiting now')
            os._exit(130)
        self.log.warning('signal %s: stopping after the work in flight (signal again to exit now)', signum)
        self.event.set()

    def __call__(self):
        if not self.event.is_set() and time.time() - self._last_check > 2:
            self._last_check = time.time()
            if STOP_FILE.exists():
                self.log.warning('%s exists: stopping after the work in flight (delete it before the next run)',
                                 STOP_FILE)
                self.event.set()
        return self.event.is_set()


def ignore_sigint():
    """ for worker processes: only the parent reacts to Ctrl-C """
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def write_atomic(path: pathlib.Path, data, mode='w'):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    with open(tmp, mode) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def write_json(path, obj):
    write_atomic(path, json.dumps(obj, indent=1, default=str) + '\n')


class TileLock:
    """ Non-blocking exclusive lock on one tile for one stage, so parallel runs never take the same tile.
        The kernel releases it when the process dies, so a killed run leaves no stale lock. """

    def __init__(self, path: pathlib.Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(path, 'w')

    def acquire(self):
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def release(self):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def read_jsonl(path):
    """ records of a JSON-lines file; a line cut off by a crash is skipped (its work is redone) """
    out = []
    if not path.exists():
        return out
    with open(path) as f:
        for ln in f:
            if ln.endswith('\n'):
                try:
                    out.append(json.loads(ln))
                except json.JSONDecodeError:
                    pass
    return out


# ---------------------------------------------------------------- Esri tile math shared by download and predict

EARTH = 2 * math.pi * 6378137.0


def world_px(lon, lat, z):
    n = 256 * 2 ** z
    return (lon + 180) / 360 * n, (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n


def window_tiles(lon, lat, z, window_m):
    """ the 256 px tiles a north-up window_m window centred on lon/lat needs, and how to cut it """
    gsd = EARTH / (256 * 2 ** z) * math.cos(math.radians(lat))
    half = int(round(window_m / gsd / 2))
    px, py = world_px(lon, lat, z)
    x0, y0 = int(round(px)) - half, int(round(py)) - half
    size = 2 * half
    tiles = [(tx, ty) for ty in range(y0 // 256, (y0 + size - 1) // 256 + 1)
             for tx in range(x0 // 256, (x0 + size - 1) // 256 + 1)]
    return tiles, (x0, y0, size, gsd)


# Esri constants and patch placement, copied from esri_fetch.py / gis_fetch.py (importing those pulls in GDAL)
TILE_URL = 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}'
META_URL = ('https://metadata.maptiles.arcgis.com/arcgis/rest/services/World_Imagery_Metadata_2026_r10/'
            'MapServer/identify')
MISSING_MD5 = 'f27d9de7f80c13501f470595e327aa6d'     # Esri's grey "map data not yet available" tile
META_LAYER = {19: 4, 18: 5, 17: 6}
OLD_TILE_CACHE = DATA / 'esri' / 'tiles'     # shared cache of the earlier experiments, read-only here
WINDOW_M = 60.0
MAX_PATCHES = 4
METERS_PER_PATCH = 20.0
MARGIN = 0.1


def positions(coords):
    """ (lon, lat, bearing_deg) of each patch centre, same placement as gis_fetch.positions """
    lat0 = coords[len(coords) // 2][1]
    k = math.cos(math.radians(lat0)) * 111_320
    pts = np.array([(x * k, y * 111_320) for x, y in coords])
    seg = np.hypot(*np.diff(pts, axis=0).T)
    cum = np.concatenate(([0], np.cumsum(seg)))
    length = cum[-1]
    n = int(min(max(length // METERS_PER_PATCH, 1), MAX_PATCHES))
    out = []
    for j in range(n):
        d = length * (MARGIN + (1 - 2 * MARGIN) * (j + 0.5) / n)
        i = min(np.searchsorted(cum, d, side='right') - 1, len(seg) - 1)
        t = (d - cum[i]) / max(seg[i], 1e-9)
        x, y = pts[i] + t * (pts[i + 1] - pts[i])
        dx, dy = pts[i + 1] - pts[i]
        out.append((x / k, y / 111_320, math.degrees(math.atan2(dy, dx))))
    return out
