#!/usr/bin/env python3
""" Merge the per-tile predictions of every finished tile (results/<tile>/pred.csv for Esri,
    results_naip/<tile>/pred.csv for NAIP) into one file: one row per OSM way with its predicted surface.

    Duplicates (the same osm_id in several tiles or from both sources) are reduced to one row:
      1. a scored row beats one without imagery (p_paved empty),
      2. then the source listed first in --sources (default esri, then naip),
      3. then the row with more patches (more of the road seen).
    Tiles without a .done marker (still running) are skipped.

    Output (gzip CSV, written atomically): osm_id, surface, p_paved, highway, tracktype, length, n_patches,
    source, src_date. surface is 'paved' if p_paved >= --threshold, 'unpaved' if below, empty if the road
    had no imagery (those rows are left out with --scored-only).

    Usage: export_surface.py [--sources esri,naip] [--threshold 0.5] [--scored-only] [--threads 8]
                             [--out $SURFACE_ML_DATA/area/export/surface_all.csv.gz]
"""
import argparse
import os
import pathlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import common as C     # noqa: E402

SOURCES = {'esri': C.RESULTS, 'naip': C.ROOT / 'results_naip'}
COLS = ['osm_id', 'highway', 'tracktype', 'length', 'p_paved', 'n_patches', 'src_date']
DTYPES = {'osm_id': 'int64', 'highway': 'string', 'tracktype': 'string', 'length': 'float32',
          'p_paved': 'float32', 'n_patches': 'float32', 'src_date': 'string'}


def read_tile(path):
    try:
        if os.path.getsize(path) < 100:     # header only: tile without roads
            return None
        return pd.read_csv(path, usecols=COLS, dtype=DTYPES)
    except FileNotFoundError:
        return None


def load(src, root, threads, log):
    tiles = [d for d in os.listdir(root) if (root / d / '.done').exists()] if root.exists() else []
    t0 = time.time()
    with ThreadPoolExecutor(threads) as ex:     # HDD: a few reads in flight help the elevator
        parts = [p for p in ex.map(read_tile, (root / t / 'pred.csv' for t in tiles)) if p is not None]
    df = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=COLS)
    df['source'] = src
    log.info('%s: %d finished tiles, %d with roads, %d rows in %.0f s', src, len(tiles), len(parts), len(df),
             time.time() - t0)
    return df


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--sources', default='esri,naip', help='comma list, earlier wins on duplicates')
    ap.add_argument('--threshold', type=float, default=0.5)
    ap.add_argument('--scored-only', action='store_true', help='leave out roads without imagery')
    ap.add_argument('--threads', type=int, default=8)
    ap.add_argument('--out', type=pathlib.Path, default=C.ROOT / 'export' / 'surface_all.csv.gz')
    a = ap.parse_args()
    log = C.setup_log('export_surface')
    srcs = a.sources.split(',')
    bad = [s for s in srcs if s not in SOURCES]
    if bad:
        sys.exit(f'unknown source(s) {bad}, known: {list(SOURCES)}')

    df = pd.concat([load(s, SOURCES[s], a.threads, log) for s in srcs], ignore_index=True)
    for c in ('highway', 'tracktype'):
        df[c] = df[c].astype('category')
    n = len(df)
    df['_noimg'] = df.p_paved.isna()
    df['_prio'] = df.source.map({s: i for i, s in enumerate(srcs)})
    df = df.sort_values(['osm_id', '_noimg', '_prio', 'n_patches'], ascending=[True, True, True, False],
                        kind='stable')
    dup = df.osm_id.duplicated(keep=False)
    if dup.any():
        d = df[dup]
        both = d.groupby('osm_id').source.nunique()
        log.info('duplicates: %d rows share %d osm_ids (%d of them seen by both sources)', dup.sum(),
                 d.osm_id.nunique(), int((both > 1).sum()))
    df = df.drop_duplicates('osm_id', keep='first')
    log.info('%d rows -> %d unique ways (%d duplicates removed)', n, len(df), n - len(df))

    df['surface'] = ''
    df.loc[df.p_paved >= a.threshold, 'surface'] = 'paved'
    df.loc[df.p_paved < a.threshold, 'surface'] = 'unpaved'
    if a.scored_only:
        df = df[~df._noimg]
    scored = int((~df._noimg).sum())
    paved = int((df.surface == 'paved').sum())
    log.info('%d ways: %d scored (%.1f%% paved), %d without imagery; by source: %s', len(df), scored,
             100 * paved / max(scored, 1), int(df._noimg.sum()), df.source.value_counts().to_dict())

    out = df[['osm_id', 'surface', 'p_paved', 'highway', 'tracktype', 'length', 'n_patches', 'source', 'src_date']]
    a.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = a.out.with_name(a.out.name + '.tmp')
    t0 = time.time()
    out.to_csv(tmp, index=False, float_format='%.4g',
               compression={'method': 'gzip', 'compresslevel': 3} if a.out.suffix == '.gz' else None)
    tmp.rename(a.out)
    log.info('wrote %s (%.0f MB) in %.0f s', a.out, a.out.stat().st_size / 1e6, time.time() - t0)


if __name__ == '__main__':
    main()
