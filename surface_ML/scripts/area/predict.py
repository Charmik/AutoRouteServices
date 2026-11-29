#!/usr/bin/env python3
""" Step 3: run the Esri model over each packed unit tile and write results/<tile>/.

    Per tile: unpack imagery/esri/<tile>.tar.zst into work/<tile>/ (or RAM with --ram), decode the JPEG XL
    tiles back to their exact original JPEGs, cut each road's windows from the tiles in memory, run the
    model (infer.Predictor: ONNX Runtime on the physical cores), then write
      results/<tile>/pred.csv       osm_id, highway, tracktype, length, p_paved, p_unpaved, n_patches, zoom, src_date
      results/<tile>/summary.json   counts, share predicted paved per highway, timings
      results/<tile>/.done          written last
    and delete the unpacked copy. The next tile is unpacked in the background while this one predicts.

    Stop / resume: Ctrl-C, SIGTERM or touching $SURFACE_ML_DATA/area/STOP stops after the current batch.
    Predictions are appended to results/<tile>/pred.partial.csv after every batch (32 roads), so a stop or
    a kill loses at most the batch in flight; a rerun skips roads already scored and reuses the unpacked copy.

    Usage: predict.py [--only cyprus] [--tile x_y_z] [--threads 4] [--workers 2] [--cascade 0.1] [--ram]
"""
import argparse
import functools
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import PIL.Image
import torch
from torch.utils.data import DataLoader, Dataset

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import common as C     # noqa: E402
from infer import Predictor     # noqa: E402  (puts scripts/ and giscience/src on sys.path)
from gis_train import collate, cut_patch     # noqa: E402

SOURCE = 'esri'
CKPTS = {'esri': C.DATA / 'esri/results_r2/20261119_131313Z/sus-epoch=02-val_acc=0.93443.ckpt',
         'naip': C.DATA / 'susformer/results_ft/20261117_223333Z/sus-epoch=06-val_acc=0.97138.ckpt'}
PATCH_M, PATCH_PX = 30.0, 128     # what both checkpoints were trained and tested with
RES = C.RESULTS                   # results/<tile>/ for Esri, results_naip/<tile>/ for NAIP (set in main)


class TileBags(Dataset):
    """ one bag of patches per road, cut from the original Esri tiles (no re-encoded windows) """

    def __init__(self, records, tiles_dir, patch_m=PATCH_M, patch_px=PATCH_PX, jpeg_q=95):
        self.records, self.dir, self.patch_m, self.patch_px = records, pathlib.Path(tiles_dir), patch_m, patch_px
        self.jpeg_q = jpeg_q

    def __len__(self):
        return len(self.records)

    @functools.lru_cache(maxsize=4096)     # per loader process; neighbouring windows share tiles
    def tile(self, z, x, y):
        return np.asarray(PIL.Image.open(self.dir / str(z) / str(x) / f'{y}.jpg').convert('RGB'))

    def window(self, lon, lat, z):
        tiles, (x0, y0, size, gsd) = C.window_tiles(lon, lat, z, C.WINDOW_M)
        gsd = round(gsd, 4)     # esri_fetch.py stored gsd to 4 decimals and training cut patches with that value
        out = np.zeros((size, size, 3), np.uint8)
        for tx, ty in tiles:
            t = self.tile(z, tx, ty)
            ax0, ay0 = max(x0, tx * 256), max(y0, ty * 256)
            ax1, ay1 = min(x0 + size, tx * 256 + 256), min(y0 + size, ty * 256 + 256)
            out[ay0 - y0:ay1 - y0, ax0 - x0:ax1 - x0] = t[ay0 - ty * 256:ay1 - ty * 256, ax0 - tx * 256:ax1 - tx * 256]
        img = PIL.Image.fromarray(out)
        if self.jpeg_q:     # the model was trained and tested on windows saved as JPEG q95: same round trip here
            buf = io.BytesIO()
            img.save(buf, format='JPEG', quality=self.jpeg_q)
            img = PIL.Image.open(io.BytesIO(buf.getvalue())).convert('RGB')
        return img, gsd

    def __getitem__(self, idx):
        wins = self.records[idx]['windows']
        patches = []
        for _k, lon, lat, bearing, z in wins:
            win, gsd = self.window(lon, lat, z)
            a = np.asarray(cut_patch(win, gsd, bearing, self.patch_m, self.patch_px)).astype(np.float32) / 255.0
            # same rule as gis_train.BagDataset: drop patches that are mostly fill, unless it is the only one
            if ((a <= 1 / 255).all(-1) | (a >= 254 / 255).all(-1)).mean() > 0.1 and len(wins) > 1:
                continue
            patches.append(torch.from_numpy(a.copy()).permute(2, 0, 1))
        if not patches:
            patches = [torch.zeros(3, self.patch_px, self.patch_px)]
        return torch.stack(patches), torch.tensor(1)


class NaipBags(Dataset):
    """ one bag per road from the stored NAIP windows (lossless, native gsd), cut as gis_train.BagDataset does """

    def __init__(self, records, wdir, patch_m=PATCH_M, patch_px=PATCH_PX):
        self.records, self.dir, self.patch_m, self.patch_px = records, pathlib.Path(wdir), patch_m, patch_px

    def __len__(self):
        return len(self.records)

    def __getitem__(self, idx):
        wins = self.records[idx]['windows']
        patches = []
        for _k, bearing, gsd, f in wins:
            win = PIL.Image.open(self.dir / f).convert('RGB')
            a = np.asarray(cut_patch(win, gsd, bearing, self.patch_m, self.patch_px)).astype(np.float32) / 255.0
            if ((a <= 1 / 255).all(-1) | (a >= 254 / 255).all(-1)).mean() > 0.1 and len(wins) > 1:
                continue
            patches.append(torch.from_numpy(a.copy()).permute(2, 0, 1))
        if not patches:
            patches = [torch.zeros(3, self.patch_px, self.patch_px)]
        return torch.stack(patches), torch.tensor(1)


def work_dir(tn, ram):
    return (pathlib.Path('/dev/shm/surface_ml_work') if ram else C.WORK) / (tn if SOURCE == 'esri' else f'{SOURCE}_{tn}')


def unpack(tn, ram, procs, stop, log):
    """ imagery/<source>/<tn>.tar.zst -> work dir with the original JPEGs; idempotent """
    wd = work_dir(tn, ram)
    if (wd / '.unpacked').exists():
        return wd
    t0 = time.time()
    shutil.rmtree(wd, ignore_errors=True)
    wd.mkdir(parents=True)
    if SOURCE == 'naip':     # plain tar of WebP windows + manifest
        with tarfile.open(C.IMAGERY / SOURCE / f'{tn}.tar') as tf:
            tf.extractall(wd, filter='data')
        (wd / '.unpacked').touch()
        return wd
    src = C.IMAGERY / SOURCE / f'{tn}.tar.zst'
    with subprocess.Popen(['zstd', '-q', '-dc', str(src)], stdout=subprocess.PIPE) as zp:
        with tarfile.open(fileobj=zp.stdout, mode='r|') as tf:
            tf.extractall(wd, filter='data')
    if zp.returncode:
        raise RuntimeError(f'zstd failed on {src}')
    jxls = list((wd / 'tiles').rglob('*.jxl')) if (wd / 'tiles').exists() else []

    def dec(f):
        if stop():
            return
        subprocess.run(['djxl', '--quiet', str(f), str(f.with_suffix('.jpg'))], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        f.unlink()
    with ThreadPoolExecutor(procs) as ex:
        list(ex.map(dec, jxls))
    if stop():
        return None     # half-decoded: not marked unpacked, redone next time
    (wd / '.unpacked').touch()
    log.info('%s: unpacked %d tiles into %s in %.0f s', tn, len(jxls), wd, time.time() - t0)
    return wd


def read_partial(path):
    """ already scored roads; a last line cut off by a kill (no newline) is dropped """
    if not path.exists():
        return pd.DataFrame(columns=['osm_id', 'p_unpaved', 'n_patches'])
    with open(path) as f:
        lines = [ln for ln in f if ln.endswith('\n')]
    if len(lines) <= 1:
        return pd.DataFrame(columns=['osm_id', 'p_unpaved', 'n_patches'])
    return pd.read_csv(io.StringIO(''.join(lines))).drop_duplicates('osm_id', keep='last')


def predict_tile(tn, wd, pred: Predictor, a, stop, log):
    rdir = RES / tn
    rdir.mkdir(parents=True, exist_ok=True)
    part_path = rdir / 'pred.partial.csv'
    manifest = C.read_jsonl(wd / 'manifest.jsonl')
    have = read_partial(part_path)
    todo = [r for r in manifest if r['windows'] and r['osm_id'] not in set(have.osm_id)]
    log.info('%s: %d roads with imagery, %d already scored, %d to score', tn,
             sum(bool(r['windows']) for r in manifest), len(have), len(todo))
    t0, last, n = time.time(), time.time(), 0
    if todo:
        ds = NaipBags(todo, wd / 'w') if SOURCE == 'naip' else TileBags(todo, wd / 'tiles', jpeg_q=a.window_jpeg_q)
        dl = DataLoader(ds, batch_size=a.batch, collate_fn=collate, num_workers=a.workers,
                        worker_init_fn=lambda _i: C.ignore_sigint(), prefetch_factor=4 if a.workers else None)
        new = not part_path.exists() or part_path.stat().st_size == 0
        with open(part_path, 'a') as f:
            if new:
                f.write('osm_id,p_unpaved,n_patches\n')
            for images, sizes, _ in dl:
                p = pred.predict(images, sizes)
                ids = [todo[n + i]['osm_id'] for i in range(len(sizes))]
                f.write(''.join(f'{o},{q:.6f},{s}\n' for o, q, s in zip(ids, p, sizes)))
                f.flush()
                n += len(sizes)
                if time.time() - last > 60:
                    log.info('%s: %d/%d roads, %.1f roads/s', tn, n, len(todo), n / (time.time() - t0))
                    last = time.time()
                if stop():
                    log.warning('%s: stopped after %d roads; rerun to continue', tn, n)
                    return False
    dt = time.time() - t0
    # final table: every road of the tile, p empty where Esri had no imagery
    scored = read_partial(part_path)
    roads = pd.read_csv(C.ROADS / f'{tn}.csv', usecols=['osm_id', 'highway', 'tracktype', 'length'])
    meta = pd.DataFrame([dict(osm_id=r['osm_id'], zoom=r.get('zoom'),     # NAIP: no zoom, date = image date
                              src_date=r.get('src_date') or (r.get('date') or '').replace('-', '') or None)
                         for r in manifest],
                        columns=['osm_id', 'zoom', 'src_date'])
    scored['osm_id'] = scored['osm_id'].astype('int64')
    meta['osm_id'] = meta['osm_id'].astype('int64')
    out = roads.merge(scored, on='osm_id', how='left').merge(meta, on='osm_id', how='left')
    out['p_paved'] = (1 - out['p_unpaved']).round(6)
    out['n_patches'] = out['n_patches'].fillna(0).astype(int)
    out = out[['osm_id', 'highway', 'tracktype', 'length', 'p_paved', 'p_unpaved', 'n_patches', 'zoom', 'src_date']]
    C.write_atomic(rdir / 'pred.csv', out.to_csv(index=False))
    s = out.dropna(subset=['p_paved'])
    summary = dict(tile=tn, roads=len(out), scored=len(s), no_imagery=int(out.p_paved.isna().sum()),
                   paved_ge_05=int((s.p_paved >= .5).sum()), paved_ge_09=int((s.p_paved >= .9).sum()),
                   by_highway={h: dict(n=len(g), paved_ge_05=round(float((g.p_paved >= .5).mean()), 3),
                                       paved_ge_09=round(float((g.p_paved >= .9).mean()), 3))
                               for h, g in s.groupby('highway')},
                   model=str(a.ckpt), cascade=a.cascade, window_jpeg_q=a.window_jpeg_q, predict_seconds=round(dt, 1),
                   roads_per_s=round(n / max(dt, 1e-9), 1), finished_at=time.strftime('%FT%T'))
    C.write_json(rdir / 'summary.json', summary)
    (rdir / '.done').touch()
    part_path.unlink(missing_ok=True)     # absent when the tile had no roads to score
    log.info('%s: %d roads, %d scored, %d no imagery, %d paved (p >= 0.5), %d (p >= 0.9); %.1f roads/s', tn,
             len(out), len(s), summary['no_imagery'], summary['paved_ge_05'], summary['paved_ge_09'],
             summary['roads_per_s'])
    return True


def main():
    ap = argparse.ArgumentParser()
    C.add_area_args(ap)
    ap.add_argument('--threads', type=int, default=os.cpu_count(), help='threads for the model (default: all of the machine)')
    ap.add_argument('--workers', type=int, default=2, help='processes cutting patches')
    ap.add_argument('--unpack-procs', type=int, default=os.cpu_count(), help='parallel djxl when unpacking the next tile')
    ap.add_argument('--batch', type=int, default=32)
    ap.add_argument('--cascade', type=float, default=None, help='see infer.py; off = exact')
    ap.add_argument('--ram', action='store_true', help='unpack into /dev/shm instead of work/')
    ap.add_argument('--keep-work', action='store_true', help='do not delete the unpacked copy')
    ap.add_argument('--source', choices=sorted(CKPTS), default='esri', help='imagery (and model) to use')
    ap.add_argument('--ckpt', default=None, help='default: the checkpoint of --source')
    ap.add_argument('--window-jpeg-q', type=int, default=95,
                    help='re-encode each window as JPEG of this quality first, as in training (0 = off)')
    a = ap.parse_args()
    global SOURCE, RES
    SOURCE = a.source
    RES = C.RESULTS if SOURCE == 'esri' else C.ROOT / f'results_{SOURCE}'
    a.ckpt = a.ckpt or str(CKPTS[SOURCE])
    if SOURCE != 'esri':
        a.window_jpeg_q = 0     # NAIP windows are lossless, as in its training (PNG)
    log = C.setup_log('predict' if SOURCE == 'esri' else f'predict_{SOURCE}')
    stop = C.Stopper(log)
    for tool in (('zstd', 'djxl') if SOURCE == 'esri' else ()):
        if not shutil.which(tool):
            sys.exit(f'{tool} not found')
    tiles = [C.name(t) for t in C.selected_tiles(a)]
    ready = [t for t in tiles if (C.IMAGERY / SOURCE / f'{t}.done').exists() and not (RES / t / '.done').exists()]
    log.info('%d tiles: %d done, %d with imagery to predict, %d without imagery yet', len(tiles),
             sum((RES / t / '.done').exists() for t in tiles), len(ready),
             sum(not (C.IMAGERY / SOURCE / f'{t}.done').exists() for t in tiles))
    sessions = max(1, a.threads // 2)
    pred = Predictor(a.ckpt, PATCH_PX, sessions, max(1, a.threads // sessions), a.cascade)
    unpacker = ThreadPoolExecutor(1)
    locks, queue = {}, []
    for t in ready:     # take the tiles no other run has
        lk = C.TileLock(RES / t / '.lock')
        if lk.acquire():
            locks[t] = lk
            queue.append(t)
        else:
            log.info('%s: another run has it, skipping', t)
    # unpack up to PREFETCH tiles ahead in the background (one at a time), so a big tile is ready even when
    # small or empty tiles sit between it and the one being predicted
    PREFETCH = 2
    futs = {}

    def ahead(i):
        for j in range(i, min(i + PREFETCH + 1, len(queue))):
            if j not in futs and not stop():
                futs[j] = unpacker.submit(unpack, queue[j], a.ram, a.threads if j == 0 else a.unpack_procs, stop, log)
    done = 0
    for i, t in enumerate(queue):
        ahead(i)
        try:
            wd = futs[i].result()
        except Exception as e:     # noqa: BLE001
            log.error('%s: unpack failed: %s: %s', t, type(e).__name__, e)
            wd = None
        ahead(i + 1)
        if wd is None or stop():
            break
        try:
            ok = predict_tile(t, wd, pred, a, stop, log)
        except Exception as e:     # noqa: BLE001  one bad tile must not stop the others
            log.exception('%s: failed (%s); skipping it, rerun to retry', t, e)
            ok = False
        if ok:
            done += 1
            if not a.keep_work:
                shutil.rmtree(wd, ignore_errors=True)
        if stop():
            break
    for f in futs.values():
        f.result()
    unpacker.shutdown()
    for lk in locks.values():
        lk.release()
    left = [t for t in tiles if not (RES / t / '.done').exists()]
    log.info('finished%s: %d tiles predicted this run; not done: %s', ' (stopped)' if stop() else '', done,
             left or 'none')
    sys.exit(130 if stop() else 0 if not left else 1)


if __name__ == '__main__':
    main()
