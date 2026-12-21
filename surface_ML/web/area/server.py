#!/usr/bin/env python3
""" Viewer for the area pipeline: pick areas/tiles from results/, see every road on a map, check it.

    Two result sets, picked with ?src= on every API call (the page passes its own ?src=):
      esri (default): $SURFACE_ML_DATA/area/results/,      Esri model on Esri imagery
      naip:           $SURFACE_ML_DATA/area/results_naip/, NAIP model on NAIP imagery (US)
    The result folder is rescanned when it changes, so newly finished tiles show up on reload.
      GET  /                         the page (index.html next to this file)
      GET  /api/index?src=           areas (from areas.txt) and the result tiles with their summary
      GET  /api/tile/<x_y_z>?src=    roads of one tile: prediction + geometry + a few tags (gzip)
      GET  /api/crop/<x_y_z>/<id>?src=[&k=i]  a 30 m patch as the model saw it (JPEG, road runs up): the middle
                                     one, or for naip patch i of the road (0 .. n_patches-1)
      GET  /api/verdicts             your saved checks
      POST /api/verdict              {"id":..., "tile":..., "v": "paved"|"unpaved"|"unsure"|null, "src":...}
    Verdicts are appended to $SURFACE_ML_DATA/area/verdicts.jsonl (last line per road wins; the truth about a
    road does not depend on the imagery, so both sources share them).

    Esri crops: the imagery archives are tar.zst and cannot be read at random, so the Esri tiles a crop needs
    are taken from the old shared tile cache, else from a small viewer cache, else fetched from Esri once.
    NAIP crops: the NAIP archives are plain tars of the stored windows; the first crop of a tile indexes its
    tar once (member offsets + manifest, cached in $SURFACE_ML_FAST/viewer_naip/), then every window is one
    small read. No request leaves the machine.

    Usage: server.py [--port 8091] [--host 0.0.0.0]
"""
import argparse
import gzip
import hashlib
import io
import json
import math
import pathlib
import sys
import tarfile
import threading
import urllib.parse
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import pandas as pd
import PIL.Image
import requests

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / 'scripts' / 'area'))
import common as C     # noqa: E402

VERDICTS = C.ROOT / 'verdicts.jsonl'
TILE_CACHE = C.FAST / 'viewer_tiles'
PATCH_M, PATCH_PX = 30.0, 128     # what predict.py feeds the model
TAGS = ['name', 'tracktype', 'service', 'smoothness', 'access', 'lit']
RES = {'esri': C.RESULTS, 'naip': C.ROOT / 'results_naip'}
NAIP_IMG = C.IMAGERY / 'naip'
NAIP_IDX = C.FAST / 'viewer_naip'
MAX_TILES = 60     # the page loads at most this many tiles at once
lock = threading.Lock()
http = requests.Session()
http.headers['User-Agent'] = 'surface-ml-viewer'


# ---------------------------------------------------------------- data

_index_cache = {}


def index(src='esri'):
    """ cached until the result folder changes (a finished tile adds a folder) """
    key = (src, RES[src].stat().st_mtime if RES[src].exists() else 0)
    with lock:
        if key in _index_cache:
            return _index_cache[key]
    out = _index(src)
    with lock:
        _index_cache[key] = out
    return out


def _index(src):
    areas = C.read_areas()
    tiles = {}
    for d in sorted(RES[src].glob('*/')) if RES[src].exists() else []:
        if not (d / '.done').exists():
            continue
        try:
            s = json.loads((d / 'summary.json').read_text())
            x, y, z = C.parse_name(d.name)
        except (OSError, ValueError):
            continue
        if not s.get('roads'):     # sea / empty tiles: nothing to show
            continue
        w, so, e, n = C.tile_bounds(x, y, z)
        tiles[d.name] = dict(roads=s.get('roads', 0), paved=s.get('paved_ge_05', 0), bounds=[w, so, e, n],
                             finished=s.get('finished_at'))
    return dict(src=src, max_tiles=MAX_TILES, areas={a: [C.name(t) for t in v['tiles']] for a, v in areas.items()},
                tiles=tiles)


_tile_cache = {}


def tile_json(tn, src='esri'):
    """ gzip'd JSON of one result tile, cached until pred.csv changes """
    pred = RES[src] / tn / 'pred.csv'
    key = (src, tn, pred.stat().st_mtime)
    with lock:
        if key in _tile_cache:
            return _tile_cache[key]
    p = pd.read_csv(pred)
    roads = pd.read_csv(C.ROADS / f'{tn}.csv', usecols=lambda c: c in {'osm_id', 'wkt', *TAGS}, dtype=str)
    roads['osm_id'] = roads.osm_id.astype('int64')
    roads = roads.drop(columns=[c for c in ('tracktype',) if c in roads and 'tracktype' in p])
    df = p.merge(roads, on='osm_id', how='left')
    out = []
    for r in df.itertuples(index=False):
        g = [[round(float(a), 6), round(float(b), 6)] for a, b in
             (q.split() for q in r.wkt[r.wkt.index('(') + 1:-1].split(','))] if isinstance(r.wkt, str) else []
        rec = dict(id=int(r.osm_id), t=tn, k=r.highway, g=g, len=round(float(r.length)),
                   p=None if pd.isna(r.p_paved) else round(float(r.p_paved), 3),
                   n=None if pd.isna(r.n_patches) else int(r.n_patches),
                   z=None if pd.isna(r.zoom) else int(r.zoom),
                   d=None if pd.isna(r.src_date) else str(int(r.src_date)))
        for tg in TAGS:
            v = getattr(r, tg, None)
            if isinstance(v, str) and v:
                rec[tg] = v
        out.append(rec)
    body = gzip.compress(json.dumps(dict(tile=tn, src=src, roads=out), separators=(',', ':')).encode(), 5)
    with lock:
        _tile_cache.clear() if len(_tile_cache) > 40 else None
        _tile_cache[key] = body
    return body


_road_index = {}


def road(tn, osm_id):
    with lock:
        idx = _road_index.get(tn)
    if idx is None:
        roads = pd.read_csv(C.ROADS / f'{tn}.csv', usecols=['osm_id', 'wkt'])
        p = pd.read_csv(C.RESULTS / tn / 'pred.csv', usecols=['osm_id', 'zoom'])
        idx = {int(a): (w, z) for a, w, z in roads.merge(p, on='osm_id').itertuples(index=False)}
        with lock:
            _road_index[tn] = idx
    return idx.get(osm_id)


def esri_tile(z, x, y):
    for f in (C.OLD_TILE_CACHE / str(z) / str(x) / f'{y}.jpg', TILE_CACHE / str(z) / str(x) / f'{y}.jpg'):
        if f.exists():
            return PIL.Image.open(f).convert('RGB')
    b = http.get(C.TILE_URL.format(z=z, x=x, y=y), timeout=20).content
    if hashlib.md5(b).hexdigest() == C.MISSING_MD5:
        return None
    C.write_atomic(TILE_CACHE / str(z) / str(x) / f'{y}.jpg', b, 'wb')
    return PIL.Image.open(io.BytesIO(b)).convert('RGB')


def cut_patch(win, gsd, bearing_deg, size_m, px):
    """ same as gis_train.cut_patch (copied so the viewer does not load torch) """
    half = win.size[0] / 2
    t = math.radians(bearing_deg)
    ahead = np.array([math.cos(t), math.sin(t)]) * size_m / 2
    right = np.array([math.sin(t), -math.cos(t)]) * size_m / 2
    quad = []
    for c in (ahead - right, -ahead - right, -ahead + right, ahead + right):
        quad += [half + c[0] / gsd, half - c[1] / gsd]
    return win.transform((px, px), PIL.Image.QUAD, quad, PIL.Image.BILINEAR)


def crop(tn, osm_id):
    """ the middle patch of the road, cut the way predict.py cuts it (window from tiles, JPEG q95, 30 m) """
    hit = road(tn, osm_id)
    if hit is None or pd.isna(hit[1]):
        return None
    wkt, z = hit[0], int(hit[1])
    coords = [tuple(map(float, q.split())) for q in wkt[wkt.index('(') + 1:-1].split(',')]
    pos = C.positions(coords)
    lon, lat, bearing = pos[round((len(pos) - 1) / 2)]
    tiles, (x0, y0, size, gsd) = C.window_tiles(lon, lat, z, C.WINDOW_M)
    out = np.zeros((size, size, 3), np.uint8)
    for tx, ty in tiles:
        im = esri_tile(z, tx, ty)
        if im is None:
            continue
        t = np.asarray(im)
        ax0, ay0 = max(x0, tx * 256), max(y0, ty * 256)
        ax1, ay1 = min(x0 + size, tx * 256 + 256), min(y0 + size, ty * 256 + 256)
        out[ay0 - y0:ay1 - y0, ax0 - x0:ax1 - x0] = t[ay0 - ty * 256:ay1 - ty * 256, ax0 - tx * 256:ax1 - tx * 256]
    buf = io.BytesIO()
    PIL.Image.fromarray(out).save(buf, format='JPEG', quality=95)
    win = PIL.Image.open(io.BytesIO(buf.getvalue())).convert('RGB')
    patch = cut_patch(win, round(gsd, 4), bearing, PATCH_M, PATCH_PX)
    buf = io.BytesIO()
    patch.save(buf, format='JPEG', quality=92)
    return buf.getvalue()


_naip_idx = {}
_naip_locks = {}


def naip_index(tn):
    """ {osm_id: [[k, bearing, gsd, file], ...]} and {member: (offset, size)} of a tile's NAIP tar """
    with lock:
        hit = _naip_idx.get(tn)
        tl = _naip_locks.setdefault(tn, threading.Lock())
    if hit:
        return hit
    with tl:     # the page asks for several patches of a new tile at once: index its tar only once
        with lock:
            hit = _naip_idx.get(tn)
        if hit:
            return hit
        return _naip_build(tn)


def _naip_build(tn):
    tar = NAIP_IMG / f'{tn}.tar'
    cache = NAIP_IDX / f'{tn}.json'
    if cache.exists() and cache.stat().st_mtime >= tar.stat().st_mtime:
        d = json.loads(cache.read_text())
    else:
        d = {'man': {}, 'mem': {}}
        with tarfile.open(tar) as tf:
            for m in tf:
                if m.name == 'manifest.jsonl':
                    for ln in tf.extractfile(m):
                        r = json.loads(ln)
                        d['man'][str(r['osm_id'])] = r.get('windows') or []
                elif m.isfile():
                    d['mem'][m.name] = [m.offset_data, m.size]
        NAIP_IDX.mkdir(parents=True, exist_ok=True)
        C.write_atomic(cache, json.dumps(d, separators=(',', ':')), 'w')
    with lock:
        if len(_naip_idx) > 20:
            _naip_idx.clear()
        _naip_idx[tn] = d
    return d


def naip_crop(tn, osm_id, k=None):
    """ patch k (index into the road's stored windows; default the middle one), cut as predict.py's NaipBags """
    d = naip_index(tn)
    wins = d['man'].get(str(osm_id))
    if not wins:
        return None
    i = round((len(wins) - 1) / 2) if k is None else k
    if not 0 <= i < len(wins):
        return None
    _k, bearing, gsd, f = wins[i]
    off, size = d['mem'][f'w/{f}']
    with open(NAIP_IMG / f'{tn}.tar', 'rb') as fh:
        fh.seek(off)
        raw = fh.read(size)
    win = PIL.Image.open(io.BytesIO(raw)).convert('RGB')
    patch = cut_patch(win, gsd, bearing, PATCH_M, PATCH_PX)
    buf = io.BytesIO()
    patch.save(buf, format='JPEG', quality=92)
    return buf.getvalue()


def verdicts():
    out = {}
    for r in C.read_jsonl(VERDICTS):
        if r.get('v'):
            out[str(r['id'])] = r
        else:
            out.pop(str(r['id']), None)
    return out


# ---------------------------------------------------------------- http

class H(BaseHTTPRequestHandler):
    def send(self, code, body, ctype, gz=False, cache=None):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        if gz:
            self.send_header('Content-Encoding', 'gzip')
        self.send_header('Cache-Control', cache or 'no-cache')
        self.end_headers()
        self.wfile.write(body)

    def js(self, obj, code=200):
        self.send(code, json.dumps(obj, separators=(',', ':')).encode(), 'application/json')

    def do_GET(self):
        path, _, qs = self.path.partition('?')
        q = urllib.parse.parse_qs(qs)
        src = q.get('src', ['esri'])[0]
        try:
            if src not in RES:
                raise ValueError(src)
            if path in ('/', '/index.html'):
                return self.send(200, (HERE / 'index.html').read_bytes(), 'text/html; charset=utf-8')
            if path == '/api/index':
                return self.js(index(src))
            if path == '/api/verdicts':
                return self.js(verdicts())
            parts = path.strip('/').split('/')
            if len(parts) == 3 and parts[:2] == ['api', 'tile']:
                tn = parts[2]
                C.parse_name(tn)
                if not (RES[src] / tn / '.done').exists():
                    return self.js({'error': 'no such tile'}, 404)
                return self.send(200, tile_json(tn, src), 'application/json', gz=True)
            if len(parts) == 4 and parts[:2] == ['api', 'crop']:
                tn, oid = parts[2], int(parts[3])
                C.parse_name(tn)
                if src == 'naip':
                    k = int(q['k'][0]) if 'k' in q else None
                    b = naip_crop(tn, oid, k)
                else:
                    b = crop(tn, oid)
                if b is None:
                    return self.js({'error': 'no crop'}, 404)
                return self.send(200, b, 'image/jpeg', cache='max-age=86400')
            return self.js({'error': 'not found'}, 404)
        except ValueError:
            return self.js({'error': 'bad request'}, 400)
        except Exception as e:     # noqa: BLE001  keep serving; show the reason
            self.log_error('%s: %r', path, e)
            return self.js({'error': str(e)}, 500)

    def do_POST(self):
        if self.path != '/api/verdict':
            return self.js({'error': 'not found'}, 404)
        try:
            n = int(self.headers.get('Content-Length', 0))
            if n > 10_000:
                raise ValueError
            r = json.loads(self.rfile.read(n))
            rec = dict(id=int(r['id']), tile=str(r.get('tile', ''))[:32],
                       v=r.get('v') if r.get('v') in ('paved', 'unpaved', 'unsure') else None,
                       p=r.get('p') if isinstance(r.get('p'), (int, float)) else None,
                       src=r.get('src') if r.get('src') in RES else 'esri', at=time.strftime('%FT%T'))
            C.parse_name(rec['tile'])
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            return self.js({'error': 'bad request'}, 400)
        with lock:
            VERDICTS.parent.mkdir(parents=True, exist_ok=True)
            with open(VERDICTS, 'a') as f:
                f.write(json.dumps(rec) + '\n')
        return self.js({'ok': True})

    def log_message(self, fmt, *args):
        if not self.path.startswith('/api/crop'):
            sys.stderr.write('%s %s\n' % (time.strftime('%F %T'), fmt % args))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', default='0.0.0.0')
    ap.add_argument('--port', type=int, default=8091)
    a = ap.parse_args()
    srv = ThreadingHTTPServer((a.host, a.port), H)
    print(f'serving on http://{a.host}:{a.port}/  (results: {RES})', flush=True)
    srv.serve_forever()


if __name__ == '__main__':
    main()
