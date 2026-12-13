#!/usr/bin/env python3
"""Report block-coverage gaps for the parallel Komoot crawl.

Reads the crawl's coordination state and prints which block ranges are DONE,
which are IN PROGRESS, and -- the thing to watch -- which are MISSING: blocks
below the frontier that have no index part, no claim, and aren't in .completed.
A MISSING range means a batch was dropped and no worker is currently on it.

Sources (block coverage, NOT index.csv id coverage):
  routes/.completed      run-length ranges of merged blocks (maintained by --merge)
  routes/index_parts/    finished-but-not-yet-merged blocks (also "done")
  routes/.claims/        blocks currently claimed (in progress); mtime = claim age

Why not index.csv: most tour ids are private/missing (403/404) and have no row,
so gaps in index.csv ids are normal and not a problem. The crawl's unit of work
is the block.

Env (same as the crawler): KOMOOT_BLOCK_SIZE, KOMOOT_START_ID, KOMOOT_MAX_ID,
KOMOOT_CLAIM_TIMEOUT. Exit code is 1 if any MISSING range exists (handy for
`watch` / alerts), else 0.

Usage:
  ./check_coverage.py            # one-shot report
  ./check_coverage.py --ids      # also show id ranges, not just block ranges
  ./check_coverage.py --watch 10 # refresh every 10s
"""

import csv
import glob
import os
import sys
import time
from argparse import ArgumentParser

import csv_maxfield  # noqa: F401  raises csv.field_size_limit to the platform max

ROUTES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "routes")
BLOCK_SIZE = int(os.environ.get("KOMOOT_BLOCK_SIZE", "1000"))
START_ID = int(os.environ.get("KOMOOT_START_ID", "1"))
_max = os.environ.get("KOMOOT_MAX_ID")
MAX_ID = int(_max) if _max not in (None, "") else None
CLAIM_TIMEOUT = float(os.environ.get("KOMOOT_CLAIM_TIMEOUT", "86400"))


def _blocks_from_completed():
    blocks = set()
    try:
        with open(os.path.join(ROUTES_DIR, ".completed")) as f:
            text = f.read().strip()
    except OSError:
        return blocks
    for tok in text.split(","):
        tok = tok.strip()
        if not tok:
            continue
        if "-" in tok:
            s, e = tok.split("-", 1)
            blocks |= set(range(int(s), int(e) + 1))
        else:
            blocks.add(int(tok))
    return blocks


def _blocks_from_dir(subdir, suffix):
    out = {}
    now = time.time()
    for p in glob.glob(os.path.join(ROUTES_DIR, subdir, f"*{suffix}")):
        name = os.path.basename(p).split(".")[0]
        try:
            b = int(name)
        except ValueError:
            continue
        try:
            out[b] = now - os.stat(p).st_mtime
        except OSError:
            out[b] = 0.0
    return out


def _to_ranges(nums):
    out = []
    for n in sorted(nums):
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return out


def _fmt(ranges, show_ids):
    if not ranges:
        return "(none)"
    parts = []
    for s, e in ranges:
        if show_ids:
            lo, hi = s * BLOCK_SIZE, (e + 1) * BLOCK_SIZE - 1
            parts.append(f"{lo}-{hi}")
        else:
            parts.append(f"{s}-{e}" if s != e else f"{s}")
    return ", ".join(parts)


def _human_age(sec):
    if sec < 90:
        return f"{int(sec)}s"
    if sec < 5400:
        return f"{int(sec / 60)}m"
    return f"{sec / 3600:.1f}h"


def report(show_ids=False):
    completed = _blocks_from_completed()
    parts = _blocks_from_dir("index_parts", ".csv")
    claims = _blocks_from_dir(".claims", ".claim")

    done = completed | set(parts)                 # merged or finished-unmerged
    start_block = START_ID // BLOCK_SIZE
    touched = done | set(claims)
    in_progress = {b: a for b, a in claims.items() if a < CLAIM_TIMEOUT}
    stale = {b: a for b, a in claims.items() if a >= CLAIM_TIMEOUT}

    # frontier = high-water mark of work done/claimed. Gaps BEHIND it are dropped
    # batches (the alarm); blocks AHEAD of it just haven't been reached yet.
    frontier = max(touched) if touched else start_block - 1
    hi = MAX_ID // BLOCK_SIZE if MAX_ID is not None else frontier

    behind = set(range(start_block, frontier + 1))
    missing = behind - done - set(claims)                         # real gaps -> alarm
    pending = set(range(frontier + 1, hi + 1)) - done - set(claims)  # not started yet

    # index.csv context (downloaded routes only)
    idx_rows = 0
    idx_path = os.path.join(ROUTES_DIR, "index.csv")
    if os.path.exists(idx_path):
        with open(idx_path, newline="") as f:
            idx_rows = max(0, sum(1 for _ in f) - 1)

    print(f"Komoot crawl coverage  (block size {BLOCK_SIZE})")
    if not touched:
        print("  frontier:    (nothing crawled yet)")
    else:
        print(f"  frontier:    block {frontier}  "
              f"(ids up to {(frontier + 1) * BLOCK_SIZE - 1})")
    print(f"  DONE:        {_fmt(_to_ranges(done), show_ids)}  "
          f"({len(done)} blocks, {len(parts)} unmerged)")
    print(f"  in progress: {_fmt(_to_ranges(in_progress), show_ids)}  "
          f"({len(in_progress)})")
    if stale:
        print(f"  STALE claim: {_fmt(_to_ranges(stale), show_ids)}  "
              f"({len(stale)} -- past CLAIM_TIMEOUT, awaiting reclaim)")
    print(f"  MISSING:     {_fmt(_to_ranges(missing), show_ids)}  "
          f"({len(missing)} blocks behind frontier)")
    if MAX_ID is not None and pending:
        print(f"  pending:     {_fmt(_to_ranges(pending), show_ids)}  "
              f"({len(pending)} blocks not yet started)")
    print(f"  index.csv:   {idx_rows} downloaded routes")

    if missing:
        print(f"status: {len(_to_ranges(missing))} MISSING range(s) behind frontier "
              f"-- dropped batches, restart a worker to recover")
        return 1
    if stale:
        print("status: OK but stale claims present (a worker died; will be reclaimed)")
        return 0
    print("status: OK -- no gaps behind frontier")
    return 0


def main():
    ap = ArgumentParser(description="Report block-coverage gaps for the crawl")
    ap.add_argument("-i", "--ids", action="store_true",
                    help="show id ranges instead of just block numbers")
    ap.add_argument("-w", "--watch", type=float, metavar="SEC", default=0,
                    help="refresh every SEC seconds")
    args = ap.parse_args()

    if not args.watch:
        return report(args.ids)
    try:
        while True:
            os.system("clear")
            print(time.strftime("%H:%M:%S"))
            report(args.ids)
            time.sleep(args.watch)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
