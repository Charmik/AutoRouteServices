#!/usr/bin/env python3
""" Daily status of the US NAIP run (download_naip.py + predict.py --source naip): roads downloaded and scored
    out of all, speed since the previous report, time left, disk, errors, and whether the run is alive.

    Each run appends a report to $SURFACE_ML_DATA/area/logs/status_daily.txt (and prints it); the numbers
    are kept in status_naip.jsonl so the next report can compute speeds. Road counts per tile are cached
    (cache/road_counts.json), since the roads CSVs do not change.

    Cron (09:00 daily):  0 9 * * * <venv>/python <repo>/surface_ML/scripts/area/status_naip.py --only us
    Usage: status_naip.py [--only us]
"""
import argparse
import datetime as dt
import glob
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import common as C     # noqa: E402

RES = C.ROOT / 'results_naip'
IMG = C.IMAGERY / 'naip'
STAGE = C.STAGING / 'naip'
HIST = C.ROOT / 'status_naip.jsonl'
REPORT = C.ROOT / 'logs' / 'status_daily.txt'
COUNTS = C.ROOT / 'cache' / 'road_counts.json'
PRED_ALONE = 20.0     # roads/s predict reaches with the whole machine (measured), used for the ETA after download


def lines(p):
    try:
        with open(p, 'rb') as f:
            return max(0, sum(1 for _ in f) - 1)
    except FileNotFoundError:
        return 0


def road_counts(tiles):
    cache = json.loads(COUNTS.read_text()) if COUNTS.exists() else {}
    for t in tiles:
        tn = C.name(t)
        if tn not in cache and (C.ROADS / f'{tn}.csv').exists():
            cache[tn] = len(pd.read_csv(C.ROADS / f'{tn}.csv', usecols=['osm_id']))     # WKT is quoted: count rows
    COUNTS.parent.mkdir(parents=True, exist_ok=True)
    tmp = COUNTS.with_suffix('.tmp')
    tmp.write_text(json.dumps(cache))
    tmp.rename(COUNTS)
    return cache


def fmt_t(s):
    if s is None:
        return 'unknown'
    d = s / 86400
    return f'{d:.1f} days' if d >= 1 else f'{s / 3600:.1f} h'


def recent_problems(since):
    """ ERROR lines and failed roads in the NAIP logs written since `since` """
    err, failed = [], 0
    since_s = dt.datetime.fromtimestamp(since).strftime('%Y-%m-%d %H:%M:%S')
    for f in sorted(glob.glob(str(C.ROOT / 'logs' / 'download_naip_*.log')) + glob.glob(str(C.ROOT / 'logs' / 'predict_naip_*.log'))):
        if os.path.getmtime(f) < since:
            continue
        with open(f, errors='replace') as fh:
            for ln in fh:
                if ln[:19] < since_s:
                    continue
                if ' ERROR ' in ln:
                    err.append(ln.strip()[:200])
                elif ' fetched ' in ln and ' failed in ' in ln:
                    try:
                        failed += int(ln.split(' windows')[1].split(', ')[1].split(' failed')[0])
                    except (IndexError, ValueError):
                        pass
    return err, failed


def main():
    ap = argparse.ArgumentParser()
    C.add_area_args(ap)
    a = ap.parse_args()
    if not a.only:
        a.only = ['us']
    now = time.time()
    tiles = C.selected_tiles(a)
    cnt = road_counts(tiles)
    total = sum(cnt.get(C.name(t), 0) for t in tiles)
    land = [t for t in tiles if cnt.get(C.name(t), 0)]

    dl = dl_tiles = pr = pr_tiles = 0
    paved = scored = no_img = 0
    for t in tiles:
        tn, n = C.name(t), cnt.get(C.name(t), 0)
        if (IMG / f'{tn}.done').exists():
            dl += n
            dl_tiles += 1
        elif (STAGE / tn / 'manifest.jsonl').exists():
            dl += lines(STAGE / tn / 'manifest.jsonl') + 1     # no header line
        if (RES / tn / '.done').exists():
            pr += n
            pr_tiles += 1
            if n:
                p = pd.read_csv(RES / tn / 'pred.csv', usecols=['p_paved']).p_paved
                scored += int(p.notna().sum())
                paved += int((p >= .5).sum())
                no_img += int(p.isna().sum())
        else:
            pr += lines(RES / tn / 'pred.partial.csv')

    prev = None
    if HIST.exists():
        hist = [json.loads(ln) for ln in HIST.read_text().splitlines() if ln.strip()]
        prev = hist[-1] if hist else None
    with open(HIST, 'a') as f:
        f.write(json.dumps(dict(t=now, total=total, dl=dl, pr=pr)) + '\n')

    def running(pat):
        out = subprocess.run(['pgrep', '-f', pat], capture_output=True, text=True).stdout.split()
        return [p for p in out if int(p) != os.getpid()]

    dl_alive, pr_alive = bool(running('area/download_naip.py')), bool(running('predict.py --source naip'))
    hours = (now - prev['t']) / 3600 if prev else None
    dl_rate = (dl - prev['dl']) / (now - prev['t']) if prev else None
    pr_rate = (pr - prev['pr']) / (now - prev['t']) if prev else None
    dl_left, pr_left = total - dl, total - pr

    eta_dl = dl_left / dl_rate if dl_rate and dl_rate > 0 else (0 if dl_left == 0 else None)
    if pr_rate and pr_rate > 0:
        if eta_dl:     # predict shares the CPU until the download is done, then runs alone at ~PRED_ALONE
            during = min(pr_left, pr_rate * eta_dl)
            eta_pr = eta_dl + (pr_left - during) / max(PRED_ALONE, pr_rate) if during < pr_left else pr_left / pr_rate
        else:
            eta_pr = pr_left / pr_rate
    else:
        eta_pr = 0 if pr_left == 0 else None

    img_gb = sum(f.stat().st_size for f in IMG.glob('*.tar')) / 1e9
    per_road = img_gb * 1e9 / dl if dl else 0
    free_tb = shutil.disk_usage(C.ROOT).free / 1e12
    errs, failed = recent_problems(prev['t'] if prev else now - 86400)

    rep = [f'===== US NAIP status {dt.datetime.now():%Y-%m-%d %H:%M} =====',
           f'roads in the US: {total:,} ({len(land):,} land tiles of {len(tiles):,})',
           f'downloaded: {dl:,} / {total:,} roads ({dl / total:.1%}), {dl_tiles:,} tiles packed; left {dl_left:,}',
           f'scored:     {pr:,} / {total:,} roads ({pr / total:.1%}), {pr_tiles:,} tiles done; left {pr_left:,}']
    if prev:
        rep.append(f'speed over the last {hours:.1f} h: download {dl_rate:.1f} roads/s ({dl_rate * 86400:,.0f}/day), '
                   f'scoring {pr_rate:.1f} roads/s ({pr_rate * 86400:,.0f}/day)')
    else:
        rep.append('speed: first report, available from the next one')
    rep.append(f'time left: download {fmt_t(eta_dl)}, scoring {fmt_t(eta_pr)}'
               + (f' (finish ~{dt.datetime.fromtimestamp(now + eta_pr):%Y-%m-%d})' if eta_pr else ''))
    if scored:
        rep.append(f'results so far: {paved / scored:.1%} of scored roads paved; {no_img / (scored + no_img):.1%} '
                   f'of roads had no NAIP imagery (mostly Alaska and Hawaii: NAIP covers the lower 48 only)')
    rep.append(f'disk: NAIP imagery {img_gb:,.0f} GB ({per_road / 1e3:.0f} KB/road, ~{per_road * total / 1e9:,.0f} GB for '
               f'the US), {free_tb:.1f} TB free on the HDD')
    rep.append(f'processes: download {"running" if dl_alive else "NOT running"}, scoring '
               f'{"running" if pr_alive else "NOT running"}'
               + ('' if dl_alive or dl_left == 0 else '  <-- download stopped before the end, check logs/run_us_naip.out')
               + ('' if pr_alive or pr_left == 0 else '  <-- scoring stopped before the end'))
    rep.append(f'problems since the last report: {failed} failed roads, {len(errs)} ERROR lines'
               + ''.join(f'\n    {e}' for e in errs[:5]))
    text = '\n'.join(rep) + '\n'
    print(text)
    with open(REPORT, 'a') as f:
        f.write(text + '\n')


if __name__ == '__main__':
    main()
