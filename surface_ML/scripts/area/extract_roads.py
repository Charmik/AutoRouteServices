#!/usr/bin/env python3
""" Step 1: untagged roads of each unit tile, straight from the local roads DB (overpass_graph_tile).

    overpass_graph_tile holds, per z9 tile, an OverpassResponseProto (AutoRoute's overpass.proto) with
    complete ways (every node, every tag) of all highways touching the tile plus a buffer. We keep ways:
      - with a road highway= value (prep_region.HIGHWAYS + footway, minus track and path except
        track + tracktype=grade1; change with --highways / --keep-track-grades),
      - with no surface= tag,
      - not area=yes / access=private / excluded service= values, at least --min-length m long,
      - whose midpoint lies in the unit tile (so each way is in exactly one tile).
    Read-only on the DB: plain SELECT, last_used_at is not touched.

    Output: roads/<x>_<y>_<z>.csv  (osm_id, wkt, lon, lat, length, class_num, tags...) — the roads.csv
    layout esri_fetch.py and gis_eval.py use. class_num is a 0 placeholder (no label).
    A tile whose CSV exists is skipped (--force redoes it). Tiles with no roads get a CSV with a header only.

    Usage: extract_roads.py [--only cyprus] [--tile 302_203_9] [--threads 4] [--force]
"""
import argparse
import csv
import io
import os
import pathlib
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import common as C     # noqa: E402
from prep_features import EXCLUDED_SERVICE, length_m     # noqa: E402
from prep_region import HIGHWAYS, TAGS     # noqa: E402

DEFAULT_HIGHWAYS = (HIGHWAYS | {'footway'}) - {'track', 'path'}
DSN = 'dbname=charmdb host=localhost'
COLS = ['osm_id', 'wkt', 'lon', 'lat', 'length', 'class_num', 'nodes_missing'] + TAGS


def _messages():
    """ OverpassResponseProto built at run time (no protoc on this box), same field numbers as overpass.proto """
    from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
    F = descriptor_pb2.FieldDescriptorProto
    fdp = descriptor_pb2.FileDescriptorProto(name='overpass_rt.proto', package='ov', syntax='proto3')

    def msg(name, fields, parent=None):
        m = (parent.nested_type if parent else fdp.message_type).add(name=name)
        for fname, num, typ, label, tname in fields:
            f = m.field.add(name=fname, number=num, type=typ, label=label)
            if tname:
                f.type_name = tname
        return m

    opt, rep = F.LABEL_OPTIONAL, F.LABEL_REPEATED
    msg('LatLon', [('lat', 1, F.TYPE_DOUBLE, opt, None), ('lon', 2, F.TYPE_DOUBLE, opt, None)])
    for mname, tag_no, extra in (('Node', 2, [('lat_lon', 3, F.TYPE_MESSAGE, opt, '.ov.LatLon')]),
                                 ('Way', 4, [('lat_lon', 2, F.TYPE_MESSAGE, opt, '.ov.LatLon'),
                                             ('nodes_ids', 3, F.TYPE_INT64, rep, None)])):
        m = msg(mname, [('id', 1, F.TYPE_INT64, opt, None),
                        ('tags', tag_no, F.TYPE_MESSAGE, rep, f'.ov.{mname}.TagsEntry')] + extra)
        e = msg('TagsEntry', [('key', 1, F.TYPE_STRING, opt, None), ('value', 2, F.TYPE_STRING, opt, None)], m)
        e.options.map_entry = True
    msg('Response', [('nodes', 1, F.TYPE_MESSAGE, rep, '.ov.Node'), ('ways', 2, F.TYPE_MESSAGE, rep, '.ov.Way'),
                     ('success', 3, F.TYPE_BOOL, opt, None)])
    pool = descriptor_pool.DescriptorPool()
    pool.Add(fdp)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName('ov.Response'))


def keep_way(tags, highways, track_grades, min_len, coords):
    hw = tags.get('highway')
    if 'surface' in tags or tags.get('area') == 'yes' or tags.get('access') == 'private':
        return False
    if tags.get('service') in EXCLUDED_SERVICE:
        return False
    if hw not in highways and not (hw == 'track' and tags.get('tracktype') in track_grades):
        return False
    return len(coords) >= 2 and length_m(coords) >= min_len


_polys = {}


def extract(tile, highways, track_grades, min_len, polys=None):
    """ polys: .poly paths; if given, keep only roads whose midpoint is inside one of them """
    import psycopg
    rings = []
    for p in polys or ():
        if p not in _polys:
            _polys[p] = C.read_poly(p)
        rings += _polys[p]
    x, y, z = tile
    k = 2 ** (z - C.DB_ZOOM)
    with psycopg.connect(DSN) as con:
        row = con.execute('SELECT response FROM overpass_graph_tile WHERE x=%s AND y=%s AND z=%s '
                          'AND source=0 AND profile=0', (x // k, y // k, C.DB_ZOOM)).fetchone()
    stats = dict(tile=C.name(tile), ways=0, kept=0, incomplete=0, outside=0)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator='\n')
    w.writerow(COLS)
    if row and row[0]:
        resp = _messages()()
        resp.ParseFromString(bytes(row[0]))
        nodes = {n.id: (n.lat_lon.lon, n.lat_lon.lat) for n in resp.nodes}
        west, south, east, north = C.tile_bounds(x, y, z)
        for way in resp.ways:
            stats['ways'] += 1
            tags = dict(way.tags)
            if 'highway' not in tags or 'surface' in tags:
                continue
            coords = [nodes[i] for i in way.nodes_ids if i in nodes]
            missing = len(way.nodes_ids) - len(coords)
            if not coords:
                continue
            lon, lat = coords[len(coords) // 2]
            if not (west <= lon < east and south < lat <= north):     # not this tile's way
                continue
            if not keep_way(tags, highways, track_grades, min_len, coords):
                continue
            if rings and not C.in_poly(rings, lon, lat):     # border tile of a polygon area
                stats['outside'] += 1
                continue
            if missing:
                stats['incomplete'] += 1
            stats['kept'] += 1
            w.writerow([way.id, 'LINESTRING (' + ', '.join(f'{a:.7f} {b:.7f}' for a, b in coords) + ')',
                        f'{lon:.7f}', f'{lat:.7f}', round(length_m(coords), 1), 0, missing]
                       + [tags.get(t, '') for t in TAGS])
    C.write_atomic(C.ROADS / f'{C.name(tile)}.csv', buf.getvalue())
    return stats


def main():
    ap = argparse.ArgumentParser()
    C.add_area_args(ap)
    ap.add_argument('--threads', type=int, default=os.cpu_count(), help='tiles decoded in parallel (processes)')
    ap.add_argument('--force', action='store_true')
    ap.add_argument('--highways', default=','.join(sorted(DEFAULT_HIGHWAYS)))
    ap.add_argument('--keep-track-grades', default='grade1', help='tracktype values of tracks to keep anyway')
    ap.add_argument('--min-length', type=float, default=20.0)
    a = ap.parse_args()
    log = C.setup_log('extract')
    stop = C.Stopper(log)
    tiles = C.selected_tiles(a)
    filters = C.tile_filters(a)
    todo = [t for t in tiles if a.force or not (C.ROADS / f'{C.name(t)}.csv').exists()]
    log.info('%d unit tiles, %d to extract', len(tiles), len(todo))
    hws, grades = set(a.highways.split(',')), set(filter(None, a.keep_track_grades.split(',')))
    total, t0 = 0, time.time()
    with ProcessPoolExecutor(a.threads, initializer=C.ignore_sigint) as ex:
        futs = {ex.submit(extract, t, hws, grades, a.min_length, filters.get(t)): t for t in todo}
        for f in as_completed(futs):
            if stop():
                ex.shutdown(cancel_futures=True)
            try:
                s = f.result()
            except Exception as e:     # noqa: BLE001
                if not isinstance(e, Exception) or 'cancel' in type(e).__name__.lower():
                    continue
                log.error('tile %s failed: %s: %s', C.name(futs[f]), type(e).__name__, e)
                continue
            total += s['kept']
            if s['ways']:
                log.info('%s: %d ways in DB tile, %d untagged roads kept (%d with nodes outside the DB tile%s)',
                         s['tile'], s['ways'], s['kept'], s['incomplete'],
                         f", {s['outside']} outside the area polygon" if s['outside'] else '')
    log.info('done: %d roads in %.0f s%s', total, time.time() - t0, ' (stopped early)' if stop() else '')
    sys.exit(130 if stop() else 0)


if __name__ == '__main__':
    main()
