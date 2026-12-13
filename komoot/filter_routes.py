#!/usr/bin/env python3
"""Filter downloaded Komoot routes by surface type and rank by popularity.

Usage:
    python3 filter_routes.py road              # mostly-paved routes (>=95%)
    python3 filter_routes.py gravel            # mostly-unpaved routes (>=50%)
    python3 filter_routes.py road --min 90     # custom paved threshold
    python3 filter_routes.py road --limit 20   # top 20 only
    python3 filter_routes.py road bike         # cycling routes only
    python3 filter_routes.py gravel bike       # cycling gravel routes

Reads routes/index.csv, which download_komoot.py --merge keeps for every route
(full parts are archived, so their .json files are no longer on disk). Surface
info only exists for *planned* tours and matched recordings; routes without it
have empty paved_pct/unpaved_pct and are reported separately.

Popularity = likes + comments. Higher = more popular = more important to
get right in routing.
"""

import argparse
import csv
import heapq
import os
import sys

import csv_maxfield  # noqa: F401  raises csv.field_size_limit to the platform max

ROUTES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "routes")
INDEX_NAME = "index.csv"

# default paved-fraction threshold per requested surface type
DEFAULTS = {"road": 95.0, "gravel": 50.0}

def _num(v, kind):
    if v in (None, ""):
        return None
    return kind(float(v)) if kind is int else kind(v)


def _record(row):
    """index.csv row -> the record dict used for filtering and printing."""
    dist = _num(row.get("distance_m"), float)
    return {
        "id": _num(row["id"], int),
        "name": row.get("name", ""),
        "sport": row.get("sport", ""),
        "type": row.get("type", ""),
        "distance_km": (dist or 0) / 1000.0,
        "elev_up": _num(row.get("elevation_up_m"), float) or 0,
        "paved_pct": _num(row.get("paved_pct"), float),
        "unpaved_pct": _num(row.get("unpaved_pct"), float),
        "likes": _num(row.get("likes"), int) or 0,
        "comments": _num(row.get("comments"), int) or 0,
        "popularity": _num(row.get("popularity"), int) or 0,
        "start_lat": _num(row.get("start_lat"), float),
        "start_lng": _num(row.get("start_lng"), float),
        "end_lat": _num(row.get("end_lat"), float),
        "end_lng": _num(row.get("end_lng"), float),
    }


def _rank(r):
    return r["popularity"], r["likes"]


def load_routes(routes_dir, keep=None, limit=None):
    """Stream routes/index.csv. -> (routes kept by keep(record) (all if None),
    most popular first, only the top `limit` held in memory if given;
    total routes; routes without surface data)."""
    total = no_surface = 0

    def kept():
        nonlocal total, no_surface
        with open(os.path.join(routes_dir, INDEX_NAME), newline="") as f:
            for row in csv.DictReader(f):
                rec = _record(row)
                total += 1
                if rec["paved_pct"] is None:
                    no_surface += 1
                if keep is None or keep(rec):
                    yield rec

    if limit:
        routes = heapq.nlargest(limit, kept(), key=_rank)
    else:
        routes = sorted(kept(), key=_rank, reverse=True)
    return routes, total, no_surface


def category_of(sport):
    from_map = {
        "jogging": "run", "hike": "walk", "mountaineering": "walk",
        "nordic_walking": "walk",
    }
    if sport in from_map:
        return from_map[sport]
    if "bicycle" in sport or "bike" in sport or sport in ("mtb", "racebike"):
        return "bike"
    return "other"


def print_table(rows, surface_type, threshold):
    if not rows:
        print(f"No routes matched '{surface_type}' (threshold {threshold:.0f}%).")
        return
    hdr = ["#", "ID", "POP", "♥", "💬", "PAVED%", "DIST km", "↑ELEV m", "CAT", "NAME"]
    widths = [3, 11, 5, 5, 4, 7, 8, 8, 5, 38]

    def fmt_row(cells):
        out = []
        for c, w in zip(cells, widths):
            s = str(c)
            if len(s) > w:
                s = s[: w - 1] + "…"
            out.append(s.ljust(w))
        return "  ".join(out)

    print(fmt_row(hdr))
    print("  ".join("-" * w for w in widths))
    for i, r in enumerate(rows, 1):
        paved = "?" if r["paved_pct"] is None else f"{r['paved_pct']:.0f}"
        print(fmt_row([
            i, r["id"], r["popularity"], r["likes"], r["comments"],
            paved, f"{r['distance_km']:.1f}",
            f"{r['elev_up']:.0f}", category_of(r["sport"]),
            r["name"],
        ]))


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("surface", choices=["road", "gravel"], nargs="?",
                    help="road = mostly paved/asphalt; gravel = mostly unpaved")
    ap.add_argument("activity", nargs="?", choices=["bike", "walk", "run"],
                    default=None,
                    help="optional activity filter, e.g. 'bike' = cycling routes only")
    ap.add_argument("--min", type=float, default=None,
                    help="min %% paved (road) or unpaved (gravel); "
                         "defaults: road=95, gravel=50")
    ap.add_argument("--limit", type=int, default=None,
                    help="show only the top N most popular")
    ap.add_argument("--dir", default=ROUTES_DIR, help="routes directory")
    args = ap.parse_args()

    if not args.surface:
        ap.error("surface is required (road or gravel)")

    threshold = args.min if args.min is not None else DEFAULTS[args.surface]

    if not os.path.isfile(os.path.join(args.dir, INDEX_NAME)):
        print(f"{INDEX_NAME} not found in {args.dir}", file=sys.stderr)
        return 1

    def keep(r):
        if args.surface == "road":
            # paved enough, OR no surface data at all (recorded activities)
            ok = r["paved_pct"] is None or r["paved_pct"] >= threshold
        else:  # gravel — needs known surface data to qualify
            ok = r["unpaved_pct"] is not None and r["unpaved_pct"] >= threshold
        return ok and (not args.activity or category_of(r["sport"]) == args.activity)

    matched, total, no_surface = load_routes(args.dir, keep, args.limit)

    metric = "paved" if args.surface == "road" else "unpaved"
    print(f"\nSurface: {args.surface} (>= {threshold:.0f}% {metric})"
          + (f", activity={args.activity}" if args.activity else "")
          + f"  |  {len(matched)} matched, sorted by popularity (likes+comments)\n")
    print_table(matched, args.surface, threshold)
    if args.surface == "road":
        print(f"\n({total} routes total; {no_surface} have no surface "
              f"data (shown with PAVED%=? — e.g. recorded activities).)")
    else:
        print(f"\n({total} routes total; {no_surface} without surface "
              f"data excluded from gravel mode.)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
