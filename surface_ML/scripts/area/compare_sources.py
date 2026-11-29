#!/usr/bin/env python3
""" Compare two imagery sources road by road on the tiles both have finished (results/ vs results_naip/).

    No ground truth here (the roads are untagged), so this measures agreement: how often both models give the
    same paved/unpaved answer at p = 0.5, per highway type and by how confident each model is, plus the
    correlation of p_paved. The disagreeing roads go to a CSV for checking by eye.

    Usage: compare_sources.py [--a esri] [--b naip] [--tiles x_y_z,...] [--out compare_esri_naip.csv]
"""
import argparse
import pathlib
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import common as C     # noqa: E402


def res_dir(src):
    return C.RESULTS if src == 'esri' else C.ROOT / f'results_{src}'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--a', default='esri')
    ap.add_argument('--b', default='naip')
    ap.add_argument('--tiles', default=None, help='comma list; default: every tile both sources finished')
    ap.add_argument('--out', default=None, help='CSV of every compared road (default: ROOT/compare_<a>_<b>.csv)')
    a = ap.parse_args()
    ra, rb = res_dir(a.a), res_dir(a.b)
    tiles = a.tiles.split(',') if a.tiles else sorted(
        d.name for d in rb.glob('*/') if (d / '.done').exists() and (ra / d.name / '.done').exists())
    rows = []
    for tn in tiles:
        pa = pd.read_csv(ra / tn / 'pred.csv', usecols=['osm_id', 'highway', 'length', 'p_paved', 'src_date'])
        pb = pd.read_csv(rb / tn / 'pred.csv', usecols=['osm_id', 'p_paved', 'src_date'])
        m = pa.merge(pb, on='osm_id', suffixes=(f'_{a.a}', f'_{a.b}')).dropna(subset=[f'p_paved_{a.a}', f'p_paved_{a.b}'])
        m['tile'] = tn
        rows.append(m)
    if not rows:
        sys.exit('no tile finished by both sources')
    df = pd.concat(rows, ignore_index=True)
    x, y = df[f'p_paved_{a.a}'], df[f'p_paved_{a.b}']
    df['agree'] = (x >= .5) == (y >= .5)
    df['conf_both'] = ((x - .5).abs() > .4) & ((y - .5).abs() > .4)
    print(f'{len(tiles)} tiles, {len(df):,} roads scored by both')
    print(f'agreement at p=0.5: {df.agree.mean():.1%}   correlation of p_paved: {np.corrcoef(x, y)[0, 1]:.3f}')
    print(f'paved share: {a.a} {(x >= .5).mean():.1%}, {a.b} {(y >= .5).mean():.1%}')
    print(f'both confident (p < 0.1 or > 0.9): {df.conf_both.mean():.1%} of roads, agreement there '
          f'{df[df.conf_both].agree.mean():.1%}')
    ct = pd.crosstab(np.where(x >= .5, f'{a.a} paved', f'{a.a} unpaved'), np.where(y >= .5, f'{a.b} paved', f'{a.b} unpaved'))
    print('\n' + ct.to_string())
    g = df.groupby('highway').agg(n=('agree', 'size'), agree=('agree', 'mean'),
                                  paved_a=(f'p_paved_{a.a}', lambda s: (s >= .5).mean()),
                                  paved_b=(f'p_paved_{a.b}', lambda s: (s >= .5).mean()))
    g = g[g.n >= 50].sort_values('n', ascending=False)
    g.columns = ['roads', 'agree', f'paved {a.a}', f'paved {a.b}']
    print('\nby highway (>= 50 roads):\n' + g.to_string(float_format=lambda v: f'{v:.1%}'))
    t = df.groupby('tile').agg(roads=('agree', 'size'), agree=('agree', 'mean'))
    print('\nby tile:\n' + t.to_string(float_format=lambda v: f'{v:.1%}'))
    out = pathlib.Path(a.out) if a.out else C.ROOT / f'compare_{a.a}_{a.b}.csv'
    df.sort_values('agree').to_csv(out, index=False)
    print(f'\nevery compared road (disagreements first): {out}')


if __name__ == '__main__':
    main()
