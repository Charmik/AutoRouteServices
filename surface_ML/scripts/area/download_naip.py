#!/usr/bin/env python3
""" Step 2 (US, NAIP): the latest NAIP image of each road, read straight from the NAIP COGs on Microsoft Planetary
    Computer, then packed per unit tile.

    The model behind it is the SUSformer fine-tuned on NAIP (97.1% on held-out roads), so the windows are cut the
    way its training data was (gis_fetch.py):
      - item = the latest NAIP item (>= 2018) whose footprint holds the road's middle node, like fetch_chips.py;
      - up to 4 positions along the road, computed in the item's own UTM grid;
      - a north-up 60 m RGB window per position at the item's native resolution (0.3-0.6 m), zero-padded at the
        item edge; only its middle 43 m is kept, all the 30 m patch can reach at any bearing.
    Windows are stored lossless (WebP lossless = the exact pixels of the PNGs training used, ~30% smaller).

    Per unit tile (staging on NVMe, then the HDD):
      staging/naip/<tile>/w/<osm_id>_<k>.webp + manifest.jsonl   one line per finished road (written last)
      imagery/naip/<tile>.tar + .done                                 packed when every road is in the manifest

    Reads are HTTP range requests on the COGs (GDAL /vsicurl), one open dataset per item and thread, so roads
    of the same item share the cached blocks. The STAC search is one request per unit tile.

    Stop / resume: Ctrl-C, SIGTERM or the STOP file; a rerun skips roads already in the manifest, so a stop loses
    at most the roads in flight (no more than --threads).

    Not spamming: --threads caps the parallel readers; HTTP 429/503 from the STAC API or the blobs back off.

    Usage: download_naip.py [--only us] [--tile x_y_z] [--threads 16]
"""
import argparse
import collections
import io
import json
import math
import os
import pathlib
import random
import shutil
import sys
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import pandas as pd
import PIL.Image
import requests
from osgeo import gdal, ogr, osr

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import common as C     # noqa: E402

gdal.UseExceptions()
ogr.UseExceptions()
for k, v in {
        'GDAL_DISABLE_READDIR_ON_OPEN': 'EMPTY_DIR',
        'CPL_VSIL_CURL_ALLOWED_EXTENSIONS': '.tif',
        'GDAL_HTTP_MULTIRANGE': 'YES',
        'GDAL_HTTP_MERGE_CONSECUTIVE_RANGES': 'YES',
        'GDAL_HTTP_MAX_RETRY': '8',
        'GDAL_HTTP_RETRY_DELAY': '2',
        'GDAL_HTTP_RETRY_CODES': '429,500,502,503,504',
        'GDAL_CACHEMAX': '1024',     # MB of decoded blocks, shared: neighbouring roads reuse them
        'VSI_CACHE': 'FALSE',
}.items():
    gdal.SetConfigOption(k, v)

SOURCE = 'naip'
STAC_SEARCH = 'https://planetarycomputer.microsoft.com/api/stac/v1/search'
SAS_URL = 'https://planetarycomputer.microsoft.com/api/sas/v1/token/naip'
MIN_YEAR = 2018     # same cut as the training data (fetch_chips.py)
WINDOW_M = 60.0     # what training stored; the 30 m patch, rotated, only ever reads the middle 30*sqrt(2) = 42.4 m
KEEP_HALF_M = 21.3  # so only that is kept (+1 px for bilinear): the patches are pixel-identical, the files half the size
STAGE = C.STAGING / SOURCE
OUT = C.IMAGERY / SOURCE

_tl = threading.local()
_token = {'value': None, 'expires': 0.0}
_token_lock = threading.Lock()


def http():
    if not hasattr(_tl, 's'):
        _tl.s = requests.Session()
        _tl.s.headers['User-Agent'] = 'road-surface-eval/0.1'
    return _tl.s


def request(method, url, log, **kw):
    for attempt in range(10):
        try:
            r = http().request(method, url, timeout=60, **kw)
        except (requests.ConnectionError, requests.Timeout):
            r = None
        if r is not None and r.status_code == 200:
            return r
        if r is not None and r.status_code not in (429, 500, 502, 503, 504):
            r.raise_for_status()
        wait_s = min(120, 2 ** attempt) * random.uniform(0.5, 1.5)
        if r is not None and r.headers.get('Retry-After', '').isdigit():
            wait_s = max(wait_s, min(300, int(r.headers['Retry-After'])))
        log.warning('%s %s: %s, retry in %.0f s', method, url.split('?')[0][-60:],
                    r.status_code if r is not None else 'no answer', wait_s)
        time.sleep(wait_s)
    raise RuntimeError(f'no answer: {url}')


def sas_token(log, force=False):
    """ shared read token for the NAIP blobs; refreshed 5 minutes before its stated expiry """
    with _token_lock:
        if force or time.time() > _token['expires']:
            d = request('GET', SAS_URL, log).json()
            _token['value'] = d['token']
            exp = pd.Timestamp(d['msft:expiry']).timestamp()
            _token['expires'] = max(time.time() + 30, exp - 300)
        return _token['value']


def search_items(tile, log):
    """ every NAIP item since MIN_YEAR over the unit tile, newest first """
    w, s, e, n = C.tile_bounds(*tile)
    body = {'collections': ['naip'], 'bbox': [w, s, e, n], 'datetime': f'{MIN_YEAR}-01-01T00:00:00Z/..', 'limit': 1000}
    url, items = STAC_SEARCH, []
    while url:
        d = request('POST', url, log, json=body).json()
        items += d['features']
        nxt = [lk for lk in d.get('links', []) if lk.get('rel') == 'next']
        url, body = (nxt[0]['href'], nxt[0].get('body', body)) if nxt else (None, None)
    items.sort(key=lambda i: (i['properties']['datetime'], i['id']), reverse=True)
    return items


def assign(items, lon, lat):
    """ index into items (newest first) of the first footprint holding each point; -1 = none """
    out = np.full(len(lon), -1)
    for j, it in enumerate(items):
        free = out < 0
        if not free.any():
            break
        g = it['geometry']
        polys = g['coordinates'] if g['type'] == 'MultiPolygon' else [g['coordinates']]
        hit = np.zeros(free.sum(), bool)
        for poly in polys:
            inside = C._in_ring(np.asarray(poly[0]), lon[free], lat[free])
            for hole in poly[1:]:
                inside &= ~C._in_ring(np.asarray(hole), lon[free], lat[free])
            hit |= inside
        idx = np.flatnonzero(free)[hit]
        out[idx] = j
    return out


def positions(line, n_max=4, per_m=20.0, margin=0.1):
    """ (x, y, bearing_deg) of each patch centre along a projected OGR line: gis_fetch.positions """
    pts = np.array([line.GetPoint_2D(i) for i in range(line.GetPointCount())])
    seg = np.hypot(*np.diff(pts, axis=0).T)
    cum = np.concatenate(([0], np.cumsum(seg)))
    length = cum[-1]
    n = int(min(max(length // per_m, 1), n_max))
    out = []
    for k in range(n):
        d = length * (margin + (1 - 2 * margin) * (k + 0.5) / n)
        i = min(np.searchsorted(cum, d, side='right') - 1, len(seg) - 1)
        t = (d - cum[i]) / max(seg[i], 1e-9)
        x, y = pts[i] + t * (pts[i + 1] - pts[i])
        dx, dy = pts[i + 1] - pts[i]
        out.append((x, y, math.degrees(math.atan2(dy, dx))))
    return out


class ItemReader:
    """ one open COG per thread; reopened with a fresh token on 403 """

    def __init__(self, item, log):
        self.item, self.log = item, log
        props = item['properties']
        epsg = props.get('proj:epsg') or int(str(props['proj:code']).split(':')[-1])
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(epsg)
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        wgs = osr.SpatialReference()
        wgs.ImportFromEPSG(4326)
        wgs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        self.tr = osr.CoordinateTransformation(wgs, srs)
        self.ds = None
        self.open()

    def open(self, force=False):
        href = self.item['assets']['image']['href']
        self.ds = gdal.Open('/vsicurl/' + href + '?' + sas_token(self.log, force))
        self.gt = self.ds.GetGeoTransform()

    def windows(self, wkt):
        line = ogr.CreateGeometryFromWkt(wkt)
        line.Transform(self.tr)
        gt, ds = self.gt, self.ds
        gsd = gt[1]
        half = int(round(WINDOW_M / gsd / 2))
        size = 2 * half
        keep = min(half, math.ceil(KEEP_HALF_M / gsd) + 1)     # the window centre stays where it was
        out = []
        for x, y, bearing in positions(line):
            col, rw = int(round((x - gt[0]) / gt[1])), int(round((y - gt[3]) / gt[5]))
            x0, y0 = col - half, rw - half
            cx0, cy0 = max(x0, 0), max(y0, 0)
            cx1, cy1 = min(x0 + size, ds.RasterXSize), min(y0 + size, ds.RasterYSize)
            win = np.zeros((size, size, 3), np.uint8)
            if cx1 > cx0 and cy1 > cy0:
                for attempt in range(3):
                    try:
                        w, h = cx1 - cx0, cy1 - cy0     # raw bytes: GDAL's numpy bridge is built for numpy 1
                        a = np.frombuffer(ds.ReadRaster(cx0, cy0, w, h, band_list=[1, 2, 3]), np.uint8).reshape(3, h, w)
                        break
                    except RuntimeError as e:
                        if attempt == 2:
                            raise
                        self.log.warning('%s: read failed (%s), reopening', self.item['id'], str(e)[:120])
                        self.open(force='403' in str(e))
                        ds = self.ds
                win[cy0 - y0:cy1 - y0, cx0 - x0:cx1 - x0] = a.transpose(1, 2, 0)
            out.append((np.ascontiguousarray(win[half - keep:half + keep, half - keep:half + keep]), round(bearing, 2), gsd))
        return out


def webp(a):
    buf = io.BytesIO()
    PIL.Image.fromarray(a).save(buf, format='WEBP', lossless=True, quality=25, method=1)     # same pixels; ~6x less CPU than method 4, same size
    return buf.getvalue()


def download_tile(tile, a, stop, log):
    tn = C.name(tile)
    roads = pd.read_csv(C.ROADS / f'{tn}.csv', usecols=['osm_id', 'wkt', 'lon', 'lat'])
    sdir = STAGE / tn
    (sdir / 'w').mkdir(parents=True, exist_ok=True)
    man_path = sdir / 'manifest.jsonl'
    done = {r['osm_id'] for r in C.read_jsonl(man_path)}
    todo = roads[~roads.osm_id.isin(done)]
    if todo.empty:
        return True
    t0 = time.time()
    items = search_items(tile, log)
    which = assign(items, todo.lon.to_numpy(), todo.lat.to_numpy())
    years = collections.Counter(items[j]['properties']['datetime'][:4] for j in which if j >= 0)
    log.info('%s: %d roads to fetch (%d done before), %d NAIP items over the tile, %d roads without NAIP; '
             'years %s', tn, len(todo), len(done), len(items), int((which < 0).sum()), dict(sorted(years.items())))
    man_lock = threading.Lock()
    man = open(man_path, 'a')

    def write(rec):
        with man_lock:
            man.write(json.dumps(rec) + '\n')
            man.flush()

    for r in todo[which < 0].itertuples():
        write(dict(osm_id=int(r.osm_id), windows=[]))
    groups = collections.defaultdict(list)
    for r, j in zip(todo.itertuples(), which):
        if j >= 0:
            groups[j].append(r)
    stats = collections.Counter()
    fail_streak = [0]

    # roads of one item are read in chunks, each with its own reader: a city can put thousands of roads on
    # one item, and one reader goes road after road (latency-bound), so chunks keep all threads busy
    chunks = [(j, g[i:i + a.chunk]) for j, g in groups.items() for i in range(0, len(g), a.chunk)]

    def run_group(job):
        j, rows = job
        it = items[j]
        if stop():
            return
        rd = ItemReader(it, log)
        date = it['properties']['datetime'][:10]
        for r in rows:
            if stop() or fail_streak[0] >= a.max_fail_streak:
                return
            try:
                wins = rd.windows(r.wkt)
            except Exception as e:     # noqa: BLE001  one road; the run stops if too many in a row fail
                stats['failed'] += 1
                fail_streak[0] += 1
                log.warning('%s: road %s failed: %s: %s', tn, r.osm_id, type(e).__name__, str(e)[:160])
                continue
            fail_streak[0] = 0
            rec = []
            for k, (win, bearing, gsd) in enumerate(wins):
                if not win.any():     # outside the item's data (all fill): no imagery, not a guess
                    stats['empty_windows'] += 1
                    continue
                f = f'{r.osm_id}_{k}.webp'
                C.write_atomic(sdir / 'w' / f, webp(win), 'wb')
                rec.append([k, bearing, gsd, f])
            write(dict(osm_id=int(r.osm_id), item=it['id'], date=date, windows=rec))
            stats['roads'] += 1
            stats['windows'] += len(rec)

    last = time.time()
    with ThreadPoolExecutor(a.threads) as ex:
        futs = [ex.submit(run_group, c) for c in sorted(chunks, key=lambda c: -len(c[1]))]
        for f in as_completed(futs):
            f.result()
            if time.time() - last > 60:
                log.info('%s: %d/%d roads, %.1f roads/s, %d failed', tn, stats['roads'], len(todo),
                         stats['roads'] / (time.time() - t0), stats['failed'])
                last = time.time()
    man.close()
    log.info('%s: fetched %d roads, %d windows (%d empty dropped), %d failed in %.0f s (%.1f roads/s)', tn,
             stats['roads'], stats['windows'], stats['empty_windows'], stats['failed'], time.time() - t0,
             stats['roads'] / max(time.time() - t0, 1e-9))
    if fail_streak[0] >= a.max_fail_streak:
        log.error('%d roads in a row failed, stopping', fail_streak[0])
        stop.event.set()
    have = {r['osm_id'] for r in C.read_jsonl(man_path)}
    return set(roads.osm_id) <= have


def pack_tile(tn, log):
    """ staging/<tn> -> imagery/naip/<tn>.tar (+ .done); WebP is compressed already, so no zstd """
    sdir = STAGE / tn
    man = C.read_jsonl(sdir / 'manifest.jsonl')
    recs = {r['osm_id']: r for r in man}     # a road written twice (rerun of a crash): last wins
    files = [w[3] for r in recs.values() for w in r['windows']]
    missing = [f for f in files if not (sdir / 'w' / f).exists()]
    if missing:
        raise RuntimeError(f'{tn}: {len(missing)} window files missing, e.g. {missing[:3]}')
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = OUT / f'{tn}.tar.tmp'
    t0 = time.time()
    with tarfile.open(tmp, 'w') as tf:
        data = ''.join(json.dumps(r) + '\n' for r in recs.values()).encode()
        ti = tarfile.TarInfo('manifest.jsonl')
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
        for f in files:
            tf.add(sdir / 'w' / f, arcname=f'w/{f}')
    with tarfile.open(tmp) as tf:     # read back before the staging copy goes
        n = sum(1 for m in tf if m.name.startswith('w/'))
    if n != len(files):
        raise RuntimeError(f'{tn}: archive has {n} windows, expected {len(files)}')
    tmp.rename(OUT / f'{tn}.tar')
    (OUT / f'{tn}.done').touch()
    shutil.rmtree(sdir)
    log.info('%s: packed %d roads, %d windows, %.1f MB in %.0f s', tn, len(recs), len(files),
             (OUT / f'{tn}.tar').stat().st_size / 1e6, time.time() - t0)


def main():
    ap = argparse.ArgumentParser()
    C.add_area_args(ap)
    ap.add_argument('--threads', type=int, default=2 * os.cpu_count(),
                    help='parallel COG readers (IO-bound; GDAL retries 429/5xx with backoff)')
    ap.add_argument('--tile-workers', type=int, default=3,
                    help='tiles downloaded at the same time, each with --threads readers')
    ap.add_argument('--chunk', type=int, default=40, help='roads per reader (one item is split into chunks)')
    ap.add_argument('--max-fail-streak', type=int, default=200)
    a = ap.parse_args()
    log = C.setup_log('download_naip')
    stop = C.Stopper(log)
    tiles = C.selected_tiles(a)
    n = collections.Counter()
    cnt_lock = threading.Lock()

    def one(t):
        tn = C.name(t)
        if stop():
            return
        if (OUT / f'{tn}.done').exists():
            with cnt_lock:
                n['done'] += 1
            return
        if not (C.ROADS / f'{tn}.csv').exists():
            log.warning('%s: no roads CSV, run extract_roads.py first', tn)
            return
        lk = C.TileLock(STAGE / f'{tn}.lock')
        if not lk.acquire():
            log.info('%s: another run has it, skipping', tn)
            return
        try:
            if download_tile(t, a, stop, log) and not stop():
                pack_tile(tn, log)
                with cnt_lock:
                    n['new'] += 1
        except Exception as e:     # noqa: BLE001  one bad tile must not stop the others
            log.exception('%s: failed (%s); rerun to retry', tn, e)
        finally:
            lk.release()
    with ThreadPoolExecutor(max(1, a.tile_workers)) as ex:
        list(ex.map(one, tiles))
    n_new, n_done = n['new'], n['done']
    left = [C.name(t) for t in tiles if not (OUT / f'{C.name(t)}.done').exists()]
    log.info('finished%s: %d tiles packed this run, %d before; not done: %d', ' (stopped)' if stop() else '',
             n_new, n_done, len(left))
    sys.exit(130 if stop() else 0 if not left else 1)


if __name__ == '__main__':
    main()
