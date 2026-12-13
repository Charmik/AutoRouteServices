#!/usr/bin/env python3
"""Derive surface data for downloaded recorded activities that lack it.

Recorded Komoot tours store only a raw GPS track - no surface breakdown.
Komoot's route planner reconstructs surfaces by snapping the track to the
road network. It does this through an unauthenticated routing endpoint:

    POST https://routing-api.routing.komoot.net/v2/import/tour
         ?sport=<sport>&_embedded=way_types,surfaces

This script walks routes/*.json, finds tours with no surface data that have
a saved .gpx track, asks that endpoint to match them, and writes the result
back into the sidecar under "surfaces" (with "surfaces_source": "matched").
filter_routes.py then treats them like any other route.

Polite by default: 1s between calls. Skips tours already enriched, so it is
safe to re-run. Run it alongside or after download_komoot.py.
"""

import glob
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

ROUTES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "routes")
IMPORT_URL = "https://routing-api.routing.komoot.net/v2/import/tour"
DELAY_SECONDS = float(os.environ.get("KOMOOT_DELAY", "0.1"))
REQUEST_TIMEOUT = 30
MAX_WAYPOINTS = 1500  # cap for huge tracks; high enough to keep surface % accurate
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"

# routing engine only accepts known sports; map ours / fall back to a sane default
KNOWN_SPORTS = {
    "touringbicycle", "mtb", "mtb_easy", "mtb_advanced", "racebike",
    "e_touringbicycle", "e_mountainbike", "e_racebike", "e_mtb",
    "jogging", "hike", "mountaineering", "nordic_walking", "downhillbike",
}
SPORT_FALLBACK = {"other": "touringbicycle", "": "touringbicycle"}

TRKPT_RE = re.compile(r'<trkpt lat="([-\d.]+)" lon="([-\d.]+)"')


def read_gpx_points(gpx_path):
    """Extract [(lat, lng), ...] from a saved GPX track."""
    try:
        with open(gpx_path) as f:
            text = f.read()
    except OSError:
        return []
    return [(float(a), float(b)) for a, b in TRKPT_RE.findall(text)]


def downsample(points, cap):
    if len(points) <= cap:
        return points
    step = len(points) / cap
    return [points[int(i * step)] for i in range(cap)]


def match_surfaces(points, sport):
    """POST the track to Komoot's import/tour and return (surfaces, way_types)
    item lists, or (None, None) on failure."""
    sport = sport if sport in KNOWN_SPORTS else SPORT_FALLBACK.get(sport, "touringbicycle")
    items = [{"lat": lat, "lng": lng, "alt": 0} for lat, lng in points]
    body = {
        "type": "tour_planned",
        "sport": sport,
        "date": "2024-01-01T00:00:00.000Z",
        "source": json.dumps({"api": "de.komoot.webapp", "type": "tour_planned"}),
        "_embedded": {"coordinates": {"items": items}},
    }
    url = f"{IMPORT_URL}?sport={sport}&_embedded=way_types,surfaces"
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(),
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/hal+json,application/json,*/*",
            "Content-Type": "application/json",
            "Origin": "https://www.komoot.com",
            "Referer": "https://www.komoot.com/",
        }, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            data = json.loads(resp.read().decode())
    except (urllib.error.HTTPError, urllib.error.URLError,
            TimeoutError, ConnectionError, json.JSONDecodeError) as e:
        print(f"    [match failed] {e}")
        return None, None
    matched = (data.get("_embedded") or {}).get("matched") or {}
    emb = matched.get("_embedded") or {}

    def items_of(key):
        v = emb.get(key)
        return v.get("items") if isinstance(v, dict) else v

    return items_of("surfaces"), items_of("way_types")


def needs_enriching(doc):
    if doc.get("surfaces"):
        return False
    if doc.get("surfaces_source") == "matched":
        return False  # already attempted/derived
    return True


def main():
    sidecars = sorted(glob.glob(os.path.join(ROUTES_DIR, "*.json")))
    sidecars = [p for p in sidecars if not os.path.basename(p).startswith(".")]
    print(f"[*] Scanning {len(sidecars)} route sidecars in {ROUTES_DIR}")
    enriched = skipped = no_track = failed = 0

    for path in sidecars:
        try:
            with open(path) as f:
                doc = json.load(f)
        except (json.JSONDecodeError, OSError):
            continue
        if not needs_enriching(doc):
            skipped += 1
            continue

        tour = doc.get("tour") or {}
        tid = tour.get("id") or os.path.splitext(os.path.basename(path))[0]
        gpx_path = os.path.join(ROUTES_DIR, f"{tid}.gpx")
        points = downsample(read_gpx_points(gpx_path), MAX_WAYPOINTS)
        if len(points) < 2:
            no_track += 1
            continue

        surfaces, way_types = match_surfaces(points, tour.get("sport", ""))
        # mark as attempted either way so re-runs don't retry forever
        doc["surfaces_source"] = "matched"
        if surfaces:
            doc["surfaces"] = surfaces
            if way_types and not doc.get("way_types"):
                doc["way_types"] = way_types
            enriched += 1
            print(f"[{tid}] matched -> {len(surfaces)} surface segments "
                  f"({tour.get('sport','?')})")
        else:
            failed += 1
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(doc, f, ensure_ascii=False)
        os.replace(tmp, path)
        time.sleep(DELAY_SECONDS)

    print(f"\n[*] Done. enriched={enriched}, failed={failed}, "
          f"no_track={no_track}, skipped(already had/attempted)={skipped}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
