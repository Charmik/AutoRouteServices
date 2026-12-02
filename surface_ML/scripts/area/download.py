#!/usr/bin/env python3
""" Step 2: lazily download Esri World Imagery for the roads of each unit tile, then pack the tile hard.

    Per road: the same window positions as esri_fetch.py (up to 4 x 60 m windows along the way, z19, else
    z18, else z17) and the capture date of the imagery. What is stored is Esri's original 256 px tiles,
    not cut windows: neighbouring roads share tiles, nothing is re-encoded, and predict.py cuts the windows
    in memory with exactly the original pixels.

    Per unit tile:
      staging/esri/<tile>/tiles/{z}/{x}/{y}.jpg|.missing   while downloading (.missing = Esri has no tile)
      staging/esri/<tile>/done.jsonl                       one line per finished road (windows + capture date)
      staging/esri/<tile>/errors.log                       failed roads, retried in later passes and reruns
    When every road is done: tiles -> lossless JPEG XL (cjxl --lossless_jpeg=1, byte-exact round trip,
    ~15% smaller), one tar per tile (zstd -3 squeezes the tar headers), a sample is decoded back and compared byte for byte, then
      imagery/esri/<tile>.tar.zst + imagery/esri/<tile>.done   (written last) and staging is deleted.

    Lazy: roads in done.jsonl and tiles already in staging are never fetched again; tiles found in the old
    shared cache ($ESRI/tiles) are hard-linked instead of downloaded; packed tiles are skipped.

    Stop / resume: Ctrl-C, SIGTERM or touching $SURFACE_ML_DATA/area/STOP stops new roads from starting;
    roads in flight (at most --threads) finish or are redone on the next run. Every file write is atomic.

    Not spamming the server: one shared token bucket (--rps requests/s over all threads). On 503 every
    thread pauses (Retry-After, else exponential backoff with jitter, max 5 min) and the rate is halved,
    then grows back slowly (+1% of --rps per 100 successes). The run stops if --max-fail-streak roads
    in a row fail. Esri's CDN does not send 429: ~650 req/s got the IP blocked with 403 for days (2026-11-23),
    so --rps is capped at MAX_RPS = 200 and only one download.py runs per machine (download.lock).
    403 or 429 = blocked: the first one stops the whole run at once (no retry, no new request from any
    thread; exit code 3), since retrying a block only makes it worse. Rerun later to resume.

    Proxies: every request goes through the proxies in scripts/proxies.txt, round-robin, one proxy per request
    (a retry goes to the next proxy); the script exits if the file is missing. A line is host:port,
    host:port:user:pass (Webshare's download format) or scheme://[user:pass@]host:port.

    Usage: download.py [--only cyprus] [--tile x_y_z] [--threads 24] [--rps 200] [--pack-procs 4] [--no-jxl]
"""
import argparse
import fcntl
import collections
import hashlib
import io
import itertools
import json
import os
import pathlib
import random
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED

import pandas as pd
import requests

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import common as C     # noqa: E402
from common import META_LAYER, META_URL, MISSING_MD5, TILE_URL, WINDOW_M, positions     # noqa: E402
from common import OLD_TILE_CACHE as OLD_CACHE     # noqa: E402

SOURCE = 'esri'
RETRIES = 8
MAX_RPS = 200     # hard cap, whatever --rps says: ~570 req/s for 7 h got the IP blocked (2026-11-23)
PROXY_FILE = pathlib.Path(__file__).resolve().parent.parent / 'proxies.txt'
_proxy_lock = threading.Lock()
_proxy_cycle = None     # round-robin over the proxy list, one step per request; None = direct
BLOCKED = threading.Event()     # set on the first 403/429: every thread stops sending
_stopper = None     # the run's C.Stopper, so a block also stops the tile/road loops


class Blocked(RuntimeError):
    pass


class Limiter:
    """ token bucket shared by all threads + global pause and AIMD rate on 429/503 """

    def __init__(self, rps, log):
        self.max_rps, self.rate, self.log = rps, float(rps), log
        self.tokens, self.t = 1.0, time.monotonic()
        self.pause_until, self.ok_since_change = 0.0, 0
        self.lock = threading.Lock()
        self.stats = collections.Counter()

    def acquire(self):
        while True:
            with self.lock:
                now = time.monotonic()
                if now < self.pause_until:
                    sleep = self.pause_until - now
                else:
                    self.tokens = min(max(self.rate / 10, 1.0), self.tokens + (now - self.t) * self.rate)
                    self.t = now
                    if self.tokens >= 1:
                        self.tokens -= 1
                        return
                    sleep = (1 - self.tokens) / self.rate
            time.sleep(min(sleep, 5))

    def success(self):
        with self.lock:
            self.ok_since_change += 1
            if self.rate < self.max_rps and self.ok_since_change >= 100:
                self.rate = min(self.max_rps, self.rate + self.max_rps * 0.01)
                self.ok_since_change = 0

    def throttled(self, code, retry_after, attempt):
        with self.lock:
            wait_s = min(300.0, (2 ** attempt) * random.uniform(0.5, 1.5))
            if retry_after and retry_after.isdigit():
                wait_s = max(wait_s, min(300, int(retry_after)))
            until = time.monotonic() + wait_s
            if until > self.pause_until + 1:     # one log line + one rate cut per throttling episode
                self.pause_until = until
                self.rate = max(1.0, self.rate / 2)
                self.ok_since_change = 0
                self.log.warning('HTTP %s: all threads pause %.0f s (Retry-After %r), rate now %.1f req/s',
                                 code, wait_s, retry_after, self.rate)


_local = threading.local()


def session():
    if not hasattr(_local, 's'):
        _local.s = requests.Session()
        _local.s.headers['User-Agent'] = 'road-surface-eval/0.1'
    return _local.s


def load_proxies(path, log):
    """ one proxy per line: host:port, host:port:user:pass or scheme://[user:pass@]host:port; blank lines and # skipped """
    global _proxy_cycle
    if not pathlib.Path(path).exists():
        sys.exit(f'{path} not found: every request goes through a proxy')

    def url(l):
        if '://' in l:
            return l
        parts = l.split(':')
        if len(parts) == 4:
            host, port, user, pw = parts
            return f'http://{user}:{pw}@{host}:{port}'
        return f'http://{l}'

    lines = [l.strip() for l in pathlib.Path(path).read_text().splitlines()]
    urls = [url(l) for l in lines if l and not l.startswith('#')]
    if not urls:
        sys.exit(f'no proxies in {path}')
    _proxy_cycle = itertools.cycle(urls)
    log.info('using %d proxies from %s, round-robin', len(urls), path)


def next_proxy():
    if _proxy_cycle is None:
        return None
    with _proxy_lock:
        u = next(_proxy_cycle)
    return {'http': u, 'https': u}


def get(url, lim: Limiter, **kw):
    for attempt in range(RETRIES):
        if BLOCKED.is_set():
            raise Blocked('stopped: the server blocked us')
        lim.acquire()
        if BLOCKED.is_set():
            raise Blocked('stopped: the server blocked us')
        try:
            proxies = next_proxy()
            r = session().get(url, timeout=60, proxies=proxies, **kw)
            lim.stats[f'http_{r.status_code}'] += 1
            if r.status_code in (403, 429):     # 403: Esri's CDN WAF blocks the IP ("Request blocked"): stop now
                if not BLOCKED.is_set():
                    BLOCKED.set()
                    via = proxies['https'].rsplit('@', 1)[-1] if proxies else 'direct'
                    lim.log.error('HTTP %s from %s (via %s): %s -- stopping the whole run, no more requests',
                                  r.status_code, url, via, ' '.join(r.text.split())[:160])
                    if _stopper is not None:
                        _stopper.event.set()
                raise Blocked(f'HTTP {r.status_code}')
            if r.status_code == 503:
                lim.throttled(r.status_code, r.headers.get('Retry-After', ''), attempt)
                continue
            if r.status_code in (500, 502, 504):
                time.sleep(min(60, 2 ** attempt) * random.uniform(0.5, 1.5))
                continue
            r.raise_for_status()
            lim.success()
            return r
        except (requests.ConnectionError, requests.Timeout) as e:
            lim.stats['timeout' if isinstance(e, requests.Timeout) else 'conn_error'] += 1
            time.sleep(min(60, 2 ** attempt) * random.uniform(0.5, 1.5))
    lim.stats['gave_up'] += 1
    raise RuntimeError(f'no answer after {RETRIES} tries: {url}')


class TileStore:
    """ the staging tile folder of one unit tile; tiles are fetched once, also across threads """

    def __init__(self, root: pathlib.Path, lim: Limiter):
        self.root, self.lim = root, lim
        self.locks = collections.defaultdict(threading.Lock)
        self.glock = threading.Lock()

    def have(self, z, x, y):
        """ True = real tile, False = Esri has none; fetched (or linked from the old cache) if needed """
        d = self.root / str(z) / str(x)
        f, miss = d / f'{y}.jpg', d / f'{y}.missing'
        with self.glock:
            lk = self.locks[(z, x, y)]
        with lk:
            if f.exists():
                return True
            if miss.exists():
                return False
            d.mkdir(parents=True, exist_ok=True)
            od = OLD_CACHE / str(z) / str(x)
            if (od / f'{y}.jpg').exists():
                try:
                    os.link(od / f'{y}.jpg', f)
                except FileExistsError:
                    pass
                except OSError:     # staging is on another filesystem (NVMe): copy
                    C.write_atomic(f, (od / f'{y}.jpg').read_bytes(), 'wb')
                self.lim.stats['tile_old_cache'] += 1
                return True
            if (od / f'{y}.missing').exists():
                miss.touch()
                return False
            b = get(TILE_URL.format(z=z, y=y, x=x), self.lim).content
            self.lim.stats['tile_net'] += 1
            if hashlib.md5(b).hexdigest() == MISSING_MD5:
                miss.touch()
                return False
            C.write_atomic(f, b, 'wb')
            return True


def capture_meta(lon, lat, z, lim):
    params = dict(geometry=f'{lon},{lat}', geometryType='esriGeometryPoint', sr=4326,
                  layers=f'all:{META_LAYER[z]}', tolerance=0, returnGeometry='false', f='json',
                  mapExtent=f'{lon - .01},{lat - .01},{lon + .01},{lat + .01}', imageDisplay='256,256,96')
    for r in get(META_URL, lim, params=params).json().get('results', []):
        if r['layerId'] == META_LAYER[z]:
            a = r['attributes']
            return dict(src_date=a.get('SRC_DATE'), src_res=a.get('SRC_RES'), src_desc=a.get('SRC_DESC'))
    return {}


def fetch_road(row, store: TileStore, lim):
    coords = [tuple(map(float, p.split())) for p in row.wkt[row.wkt.index('(') + 1:-1].split(',')]
    wins, zooms = [], []
    for k, (lon, lat, bearing) in enumerate(positions(coords)):
        for z in (19, 18, 17):
            tiles, _ = C.window_tiles(lon, lat, z, WINDOW_M)
            if all(store.have(z, tx, ty) for tx, ty in tiles):
                wins.append([k, round(lon, 8), round(lat, 8), round(bearing, 2), z])
                zooms.append(z)
                break
    rec = dict(osm_id=int(row.osm_id), windows=wins, zoom=min(zooms) if zooms else None)
    if zooms:
        rec.update(capture_meta(row.lon, row.lat, rec['zoom'], lim))
    return rec


def run_tile_download(tile, a, lim, stop, log):
    """ True when every road of the tile is done (or failed for good within --allow-failed-pct) """
    tn = C.name(tile)
    sdir = C.STAGING / SOURCE / tn
    roads = pd.read_csv(C.ROADS / f'{tn}.csv', usecols=['osm_id', 'wkt', 'lon', 'lat'])
    sdir.mkdir(parents=True, exist_ok=True)
    done_path, err_path = sdir / 'done.jsonl', sdir / 'errors.log'
    store = TileStore(sdir / 'tiles', lim)
    stale = list(sdir.rglob('*.tmp'))     # left by a killed run; their tiles are simply fetched again
    for f in stale:
        f.unlink()
    if stale:
        log.info('%s: removed %d half-written files from a killed run', tn, len(stale))
    failed = {}
    for p in range(1, a.passes + 1):
        done = {r['osm_id'] for r in C.read_jsonl(done_path)}
        todo = roads[~roads.osm_id.isin(done)]
        if todo.empty:
            break
        if p > 1:
            log.info('%s: pass %d for %d failed roads after a %d s cool-down', tn, p, len(todo), a.cooldown)
            for _ in range(a.cooldown):
                if stop():
                    return False
                time.sleep(1)
        log.info('%s: %d roads, %d done, %d to fetch (pass %d)', tn, len(roads), len(done), len(todo), p)
        failed, streak, t0, last = {}, 0, time.time(), time.time()
        with open(done_path, 'a') as fd, open(err_path, 'a') as fe, ThreadPoolExecutor(a.threads) as ex:
            it = iter(todo.itertuples())
            futs = {}
            n_done = 0
            while True:     # keep at most 2 x threads roads submitted, so a stop leaves little in flight
                while not stop() and len(futs) < 2 * a.threads:
                    r = next(it, None)
                    if r is None:
                        break
                    futs[ex.submit(fetch_road, r, store, lim)] = r.osm_id
                if not futs:
                    break
                fin, _ = wait(futs, timeout=5, return_when=FIRST_COMPLETED)
                for f in fin:
                    oid = futs.pop(f)
                    try:
                        rec = f.result()
                    except Exception as e:     # noqa: BLE001
                        failed[oid] = f'{type(e).__name__}: {str(e)[:300]}'
                        fe.write(f'{time.strftime("%Y-%m-%dT%H:%M:%S")}\tpass {p}\t{oid}\t{failed[oid]}\n')
                        fe.flush()
                        streak += 1
                        if streak >= a.max_fail_streak:
                            log.error('%d roads in a row failed (last: %s), stopping', streak, failed[oid])
                            stop.event.set()
                        continue
                    streak = 0
                    fd.write(json.dumps(rec) + '\n')     # one write per road: a crash cuts at most this line
                    fd.flush()
                    n_done += 1
                if time.time() - last > 60:
                    log.info('%s: %d/%d roads this pass, %.1f roads/s, %d failed, rate %.1f req/s, %s', tn, n_done,
                             len(todo), n_done / (time.time() - t0), len(failed), lim.rate, dict(lim.stats))
                    last = time.time()
        log.info('%s: pass %d finished: %d fetched, %d failed in %.0f s; %s', tn, p, n_done, len(failed),
                 time.time() - t0, dict(lim.stats))
        if stop():
            return False
    done = {r['osm_id'] for r in C.read_jsonl(done_path)}
    left = int((~roads.osm_id.isin(done)).sum())
    if left and left > len(roads) * a.allow_failed_pct / 100:
        log.error('%s: %d of %d roads still fail after %d passes (see %s); not packing. Rerun to retry.',
                  tn, left, len(roads), a.passes, err_path)
        return False
    if left:
        log.warning('%s: packing without %d roads that keep failing (<= %.1f%%)', tn, left, a.allow_failed_pct)
    return True


def fill_gaps(sdir, recs, lim, log):
    """ every tile a finished road's windows need must be in staging (or marked missing) before packing;
        fetch any that are not (seen once: a tile lost while staging was moved between disks) """
    store = TileStore(sdir / 'tiles', lim)
    gaps = set()
    for r in recs.values():
        for _k, lon, lat, _b, z in r['windows']:
            for tx, ty in C.window_tiles(lon, lat, z, WINDOW_M)[0]:
                d = sdir / 'tiles' / str(z) / str(tx)
                if not (d / f'{ty}.jpg').exists() and not (d / f'{ty}.missing').exists():
                    gaps.add((z, tx, ty))
    for z, tx, ty in sorted(gaps):
        if not store.have(z, tx, ty):
            log.warning('%s: tile %d/%d/%d is gone at Esri now; its road loses that window', sdir.name, z, tx, ty)
    if gaps:
        log.warning('%s: %d tile(s) referenced by done roads were not in staging; fetched them', sdir.name,
                    len(gaps))


def pack_tile(tile, a, lim, stop, log):
    """ staging -> imagery/<source>/<tile>.tar (+ .done); safe to redo after any interruption """
    tn = C.name(tile)
    sdir = C.STAGING / SOURCE / tn
    out_dir = C.IMAGERY / SOURCE
    tar_path, done_path = out_dir / f'{tn}.tar.zst', out_dir / f'{tn}.done'
    t0 = time.time()
    recs = {r['osm_id']: r for r in C.read_jsonl(sdir / 'done.jsonl')}     # last record per road wins
    roads = pd.read_csv(C.ROADS / f'{tn}.csv', usecols=['osm_id'])
    failed = sorted(set(roads.osm_id) - set(recs))
    fill_gaps(sdir, recs, lim, log)
    jpgs = sorted((sdir / 'tiles').rglob('*.jpg')) if (sdir / 'tiles').exists() else []
    missing = sorted((sdir / 'tiles').rglob('*.missing')) if (sdir / 'tiles').exists() else []
    jdir = sdir / 'jxl'
    use_jxl = not a.no_jxl

    def enc(src):
        rel = src.relative_to(sdir / 'tiles')
        dst = (jdir / rel).with_suffix('.jxl')
        if dst.exists():
            return dst
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix('.jxl.tmp')
        subprocess.run(['cjxl', '--quiet', '--lossless_jpeg=1', '-e', '7', str(src), str(tmp)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        tmp.replace(dst)
        return dst

    if use_jxl and jpgs:
        with ThreadPoolExecutor(a.pack_procs) as ex:
            futs = [ex.submit(enc, f) for f in jpgs]
            for f in as_completed(futs):
                if stop():
                    ex.shutdown(cancel_futures=True)
                    log.warning('%s: packing interrupted, will be redone', tn)
                    return False
                f.result()
    manifest = ''.join(json.dumps(recs[k]) + '\n' for k in sorted(recs))
    tmp_tar = out_dir / f'{tn}.tar.tmp'
    out_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tmp_tar, 'w', format=tarfile.GNU_FORMAT) as tf:
        data = manifest.encode()
        ti = tarfile.TarInfo('manifest.jsonl')
        ti.size, ti.mtime = len(data), int(time.time())
        tf.addfile(ti, io.BytesIO(data))
        miss = ''.join(str(m.relative_to(sdir / 'tiles').with_suffix('')) + '\n' for m in missing).encode()
        ti = tarfile.TarInfo('missing.txt')
        ti.size, ti.mtime = len(miss), int(time.time())
        tf.addfile(ti, io.BytesIO(miss))
        for f in jpgs:
            rel = f.relative_to(sdir / 'tiles')
            src = (jdir / rel).with_suffix('.jxl') if use_jxl else f
            tf.add(src, arcname='tiles/' + str(rel.with_suffix(src.suffix)))
    tmp_zst = out_dir / f'{tn}.tar.zst.tmp'
    subprocess.run(['zstd', '-q', '-f', '-3', '-T2', str(tmp_tar), '-o', str(tmp_zst)], check=True)
    tmp_tar.unlink()
    with open(tmp_zst, 'rb') as fh:
        os.fsync(fh.fileno())
    # verify: a sample decodes back to the exact original JPEG bytes
    bad = 0
    if use_jxl and jpgs:
        sample = random.Random(0).sample(jpgs, min(len(jpgs), max(20, len(jpgs) // 50)))
        vdir = sdir / 'verify'
        vdir.mkdir(exist_ok=True)
        for f in sample:
            rel = f.relative_to(sdir / 'tiles')
            out = vdir / 'x.jpg'
            subprocess.run(['djxl', '--quiet', str((jdir / rel).with_suffix('.jxl')), str(out)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            bad += out.read_bytes() != f.read_bytes()
        if bad:
            log.error('%s: %d of %d sampled tiles do not round-trip exactly; keeping staging, not packed',
                      tn, bad, len(sample))
            tmp_zst.unlink()
            return False
    tmp_zst.replace(tar_path)
    orig = sum(f.stat().st_size for f in jpgs)
    info = dict(tile=tn, source=SOURCE, roads=len(roads), roads_done=len(recs), failed_roads=failed,
                windows=sum(len(r['windows']) for r in recs.values()), tiles=len(jpgs), tiles_missing=len(missing),
                jpeg_bytes=orig, tar_bytes=tar_path.stat().st_size, jxl=use_jxl, packed_at=time.strftime('%FT%T'))
    C.write_json(done_path, info)
    shutil.rmtree(sdir)
    log.info('%s: packed %d tiles %.1f MB -> %.1f MB (%.0f%%) in %.0f s, %d roads, %d windows', tn, len(jpgs),
             orig / 1e6, info['tar_bytes'] / 1e6, 100 * info['tar_bytes'] / orig if orig else 0, time.time() - t0,
             len(recs), info['windows'])
    return True


def main():
    ap = argparse.ArgumentParser()
    C.add_area_args(ap)
    ap.add_argument('--threads', type=int, default=3 * os.cpu_count(),
                    help='parallel road downloads (IO-bound, so 3x the CPU threads); on 429 the shared rate limit backs off')
    ap.add_argument('--rps', type=float, default=200,
                    help=f'max requests/s over all threads (capped at {MAX_RPS}); halved on every 503, then grows back slowly; 403/429 stop the run')
    ap.add_argument('--pack-procs', type=int, default=os.cpu_count(), help='parallel cjxl encoders when packing')
    ap.add_argument('--no-jxl', action='store_true', help='pack the original JPEGs (no cjxl)')
    ap.add_argument('--passes', type=int, default=3)
    ap.add_argument('--cooldown', type=int, default=60, help='seconds before retrying failed roads')
    ap.add_argument('--allow-failed-pct', type=float, default=0.5)
    ap.add_argument('--max-fail-streak', type=int, default=200)
    a = ap.parse_args()
    global _stopper
    log = C.setup_log('download')
    load_proxies(PROXY_FILE, log)
    stop = C.Stopper(log)
    _stopper = stop
    if not a.no_jxl and not shutil.which('cjxl'):
        sys.exit('cjxl not found: sudo apt install libjxl-tools, or pass --no-jxl')
    if a.rps > MAX_RPS:
        log.warning('--rps %g is above the hard cap, using %d', a.rps, MAX_RPS)
        a.rps = MAX_RPS
    # one downloader per machine, so the cap holds for the IP and not per process
    one = open(C.ROOT / 'download.lock', 'w')
    try:
        fcntl.flock(one, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit('another download.py is running (one per machine: the rate cap is per IP)')
    lim = Limiter(a.rps, log)
    tiles = C.selected_tiles(a)
    packer = ThreadPoolExecutor(1)     # pack tile i while tile i+1 downloads
    packing = []
    n_skip = 0
    for t in tiles:
        tn = C.name(t)
        if stop():
            break
        if (C.IMAGERY / SOURCE / f'{tn}.done').exists():
            n_skip += 1
            continue
        if not (C.ROADS / f'{tn}.csv').exists():
            log.warning('%s: no roads CSV, run extract_roads.py first', tn)
            continue
        lock = C.TileLock(C.STAGING / SOURCE / f'.{tn}.lock')
        if not lock.acquire():
            log.info('%s: another run has it, skipping', tn)
            continue
        if run_tile_download(t, a, lim, stop, log) and not stop():
            def job(t=t, lock=lock):
                try:
                    return pack_tile(t, a, lim, stop, log)
                finally:
                    lock.release()
            packing.append(packer.submit(job))
        else:
            lock.release()
    log.info('%d tiles already packed; waiting for %d pack job(s)', n_skip, sum(not f.done() for f in packing))
    ok = all(f.result() for f in packing)
    packer.shutdown()
    left = [C.name(t) for t in tiles if not (C.IMAGERY / SOURCE / f'{C.name(t)}.done').exists()
            and (C.ROADS / f'{C.name(t)}.csv').exists()]
    log.info('finished%s: http %s; tiles not packed yet: %s', ' (stopped)' if stop() else '', dict(lim.stats),
             left or 'none')
    if BLOCKED.is_set():
        log.error('stopped because the server answered 403/429 (blocked); rerun later to resume')
        sys.exit(3)
    sys.exit(130 if stop() else 0 if ok and not left else 1)


if __name__ == '__main__':
    main()
