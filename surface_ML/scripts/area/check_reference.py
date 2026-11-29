#!/usr/bin/env python3
""" Check that the inference engine (infer.py) still gives the frozen reference predictions.

    The reference is $SURFACE_ML_DATA/area/reference/<name>/: roads.csv, pred_ref.csv (made by gis_eval.py,
    the original slow path) and meta.json (windows dir, checkpoint, patch size). cy_test = the 1,500-road
    Cyprus test set, never trained on.

    Exact mode (default) passes when no road changes side of 0.5 and max |dp| <= --tol.
    With --cascade T it reports the differences and passes when at most --max-flip-pct of the calls change.

    Usage: check_reference.py [--ref cy_test] [--limit 300] [--cascade 0.1] [--sessions 2] [--threads-per-session 2]
    Exit code 0 = pass, 1 = fail.
"""
import argparse
import json
import pathlib
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from infer import DATA, run     # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--ref', default='cy_test')
    ap.add_argument('--limit', type=int, default=0, help='first N roads only (300 takes ~20 s)')
    ap.add_argument('--cascade', type=float, default=None)
    ap.add_argument('--sessions', type=int, default=2)
    ap.add_argument('--threads-per-session', type=int, default=2)
    ap.add_argument('--workers', type=int, default=2)
    ap.add_argument('--tol', type=float, default=1e-3)
    ap.add_argument('--max-flip-pct', type=float, default=0.5)
    a = ap.parse_args()

    rdir = DATA / 'area' / 'reference' / a.ref
    meta = json.loads((rdir / 'meta.json').read_text())
    ref = pd.read_csv(rdir / 'pred_ref.csv')
    roads = rdir / 'roads.csv'
    if a.limit:
        sub = pd.read_csv(roads)
        sub = sub[sub.osm_id.isin(ref.osm_id.iloc[:a.limit])]
        roads = rdir / f'.roads_first{a.limit}.csv'
        sub.to_csv(roads, index=False)
    out, stats = run(meta['ckpt'], meta['windows_dir'], roads, meta['patch_m'], meta['patch_px'], a.cascade,
                     a.sessions, a.threads_per_session, a.workers)
    m = ref.merge(out, on='osm_id', suffixes=('_ref', '_new'))
    missing = len(ref) - len(m) if not a.limit else min(a.limit, len(ref)) - len(m)
    dp = (m.p_unpaved_new - m.p_unpaved_ref).abs()
    flips = int(((m.p_unpaved_new > .5) != (m.p_unpaved_ref > .5)).sum())
    acc_ref = ((m.p_unpaved_ref > .5).astype(int) == m.y_true_ref).mean()
    acc_new = ((m.p_unpaved_new > .5).astype(int) == m.y_true_ref).mean()
    ok = missing == 0 and (flips <= len(m) * a.max_flip_pct / 100 if a.cascade else flips == 0 and dp.max() <= a.tol)
    print(json.dumps(dict(ref=a.ref, mode=f'cascade {a.cascade}' if a.cascade else 'exact', **stats,
                          patches_saved_pct=round(100 * (1 - stats['patches_run'] / max(stats['patches_total'], 1)), 1),
                          compared=len(m), missing=missing, max_abs_dp=float(f'{dp.max():.2e}'),
                          mean_abs_dp=float(f'{dp.mean():.2e}'), flips=flips,
                          acc_ref=round(acc_ref, 4), acc_new=round(acc_new, 4),
                          ref_roads_per_s=round(len(ref) / meta['seconds'], 1),
                          result='PASS' if ok else 'FAIL'), indent=1))
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()
