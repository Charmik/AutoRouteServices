#!/usr/bin/env python3
""" Ground-truth check of the NAIP area path: score roads that DO have a surface tag, in the given unit tiles,
    with exactly the pipeline's fetch (download_naip.py) and model (predict.py --source naip), and report
    accuracy against the tag.

    Labels are the 8 surfaces the models were trained on: asphalt, bricks, concrete, paving_stones = paved;
    compacted, dirt, gravel, ground = unpaved. Roads the NAIP model saw in training or validation are left
    out, so this is a fresh test. The sample is balanced: --per-class roads of each label, drawn at random.

    Windows go to staging/naip_validate/ and are deleted at the end (--keep to keep them).

    Usage: validate_tagged.py --tiles 81_191_9,82_191_9 [--per-class 1000] [--threads 32]
"""
import argparse
import collections
import io
import json
import pathlib
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import psycopg
from torch.utils.data import DataLoader

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import common as C     # noqa: E402
import download_naip as N     # noqa: E402
import extract_roads as E     # noqa: E402
import predict as PR     # noqa: E402
from infer import Predictor     # noqa: E402
from gis_train import collate     # noqa: E402

PAVED = {'asphalt', 'bricks', 'concrete', 'paving_stones'}
UNPAVED = {'compacted', 'dirt', 'gravel', 'ground'}
SEEN = [C.DATA / 'susformer/train/windows.csv', C.DATA / 'susformer/val/windows.csv']


def tagged_roads(tile):
    """ ways of the tile with a road highway= and one of the 8 surfaces (no other filter than the pipeline's) """
    x, y, z = tile
    with psycopg.connect(E.DSN) as con:
        row = con.execute('SELECT response FROM overpass_graph_tile WHERE x=%s AND y=%s AND z=%s '
                          'AND source=0 AND profile=0', (x, y, z)).fetchone()
    out = []
    if not (row and row[0]):
        return out
    resp = E._messages()()
    resp.ParseFromString(bytes(row[0]))
    nodes = {n.id: (n.lat_lon.lon, n.lat_lon.lat) for n in resp.nodes}
    west, south, east, north = C.tile_bounds(x, y, z)
    for way in resp.ways:
        tags = dict(way.tags)
        surf = tags.get('surface')
        if surf not in PAVED | UNPAVED:
            continue
        coords = [nodes[i] for i in way.nodes_ids if i in nodes]
        if len(coords) < 2:
            continue
        lon, lat = coords[len(coords) // 2]
        if not (west <= lon < east and south < lat <= north):
            continue
        t2 = {k: v for k, v in tags.items() if k != 'surface'}     # judge it as if untagged
        if not E.keep_way(t2, E.DEFAULT_HIGHWAYS, {'grade1'}, 20.0, coords):
            continue
        out.append(dict(osm_id=way.id, wkt='LINESTRING (' + ', '.join(f'{a:.7f} {b:.7f}' for a, b in coords) + ')',
                        lon=lon, lat=lat, highway=tags.get('highway'), surface=surf, unpaved=int(surf in UNPAVED),
                        tile=C.name(tile)))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--tiles', required=True)
    ap.add_argument('--per-class', type=int, default=1000)
    ap.add_argument('--threads', type=int, default=32)
    ap.add_argument('--model-threads', type=int, default=4)
    ap.add_argument('--keep', action='store_true')
    a = ap.parse_args()
    log = C.setup_log('validate_naip')
    tiles = [C.parse_name(t) for t in a.tiles.split(',')]
    seen = set()
    for f in SEEN:
        seen |= set(pd.read_csv(f, usecols=['osm_id']).osm_id)
    rows = [r for t in tiles for r in tagged_roads(t)]
    df = pd.DataFrame(rows)
    n_all = len(df)
    df = df[~df.osm_id.isin(seen)]
    log.info('%d tagged roads in %d tiles, %d after dropping the %d the model saw in training/validation; '
             'paved %d, unpaved %d', n_all, len(tiles), len(df), n_all - len(df), (df.unpaved == 0).sum(), df.unpaved.sum())
    df = pd.concat([g.sample(min(len(g), a.per_class), random_state=1) for _, g in df.groupby('unpaved')])
    sdir = C.STAGING / 'naip_validate'
    shutil.rmtree(sdir, ignore_errors=True)
    (sdir / 'w').mkdir(parents=True)

    # fetch: same item choice and windows as download_naip.download_tile
    recs, lock = [], threading.Lock()
    t0 = time.time()
    for tn, g in df.groupby('tile'):
        items = N.search_items(C.parse_name(tn), log)
        which = N.assign(items, g.lon.to_numpy(), g.lat.to_numpy())
        groups = collections.defaultdict(list)
        for r, j in zip(g.itertuples(), which):
            if j >= 0:
                groups[j].append(r)

        def run(j):
            rd = N.ItemReader(items[j], log)
            for r in groups[j]:
                try:
                    wins = rd.windows(r.wkt)
                except Exception as e:     # noqa: BLE001
                    log.warning('road %s: %s', r.osm_id, e)
                    continue
                rec = []
                for k, (win, bearing, gsd) in enumerate(wins):
                    if not win.any():     # same rule as download_naip.py
                        continue
                    f = f'{r.osm_id}_{k}.webp'
                    (sdir / 'w' / f).write_bytes(N.webp(win))
                    rec.append([k, bearing, gsd, f])
                if not rec:
                    continue
                with lock:
                    recs.append(dict(osm_id=int(r.osm_id), date=items[j]['properties']['datetime'][:10], windows=rec))
        with ThreadPoolExecutor(a.threads) as ex:
            list(ex.map(run, groups))
    log.info('fetched %d of %d roads in %.0f s', len(recs), len(df), time.time() - t0)

    # score: predict.py's NAIP dataset and the NAIP checkpoint
    pred = Predictor(str(PR.CKPTS['naip']), PR.PATCH_PX, max(1, a.model_threads // 2), 2, None)
    dl = DataLoader(PR.NaipBags(recs, sdir / 'w'), batch_size=32, collate_fn=collate, num_workers=2)
    ps, i = [], 0
    for images, sizes, _ in dl:
        ps += list(pred.predict(images, sizes))
        i += len(sizes)
    out = df.merge(pd.DataFrame(dict(osm_id=[r['osm_id'] for r in recs], date=[r['date'] for r in recs],
                                     p_unpaved=ps)), on='osm_id')
    out['correct'] = (out.p_unpaved >= .5) == (out.unpaved == 1)
    acc = out.correct.mean()
    bal = out.groupby('unpaved').correct.mean().mean()
    print(f'\n{len(out)} tagged roads (balanced, never seen in training): accuracy {acc:.1%}, balanced {bal:.1%}')
    print(f'  paved roads called paved {out[out.unpaved == 0].correct.mean():.1%}, '
          f'unpaved called unpaved {out[out.unpaved == 1].correct.mean():.1%}')
    g = out.groupby('highway').agg(n=('correct', 'size'), acc=('correct', 'mean'), unpaved_share=('unpaved', 'mean'))
    print('\nby highway (>= 30):\n' + g[g.n >= 30].sort_values('n', ascending=False).to_string(float_format=lambda v: f'{v:.1%}'))
    g = out.groupby('surface').agg(n=('correct', 'size'), acc=('correct', 'mean'))
    print('\nby surface:\n' + g.sort_values('n', ascending=False).to_string(float_format=lambda v: f'{v:.1%}'))
    g = out.groupby('tile').agg(n=('correct', 'size'), acc=('correct', 'mean'))
    print('\nby tile:\n' + g.to_string(float_format=lambda v: f'{v:.1%}'))
    res = C.ROOT / 'validate_naip.csv'
    out.to_csv(res, index=False)
    print(f'\nper road: {res}')
    if not a.keep:
        shutil.rmtree(sdir, ignore_errors=True)


if __name__ == '__main__':
    main()
