#!/usr/bin/env python3
"""Tests for komoot_archive (GPX codec, archive_part) and the merge that archives
full parts and rebuilds index.csv from per-part caches (stdlib unittest).

Run: python3 -m unittest test_archive -v
"""
import csv
import errno
import io
import json
import lzma
import os
import tarfile
import tempfile
import unittest
from unittest import mock

import download_komoot as dk
import filter_routes
import komoot_archive as ka


def tour(tid, recorded=True, name="Tour"):
    t = {"id": tid, "name": name, "sport": "touringbicycle",
         "type": "tour_recorded" if recorded else "tour_planned",
         "distance": 12345.6, "duration": 3600, "elevation_up": 100.0,
         "elevation_down": 90.0, "status": "public",
         "start_point": {"lat": 34.7, "lng": 33.0}}
    if recorded:
        t["date"] = "2022-12-28T11:35:23.000Z"
    return t


def coords(n=5, lat=34.6812345, lng=33.0405491, ele=True, t=True):
    out = []
    for i in range(n):
        c = {"lat": lat + i * 0.0001234, "lng": lng - i * 0.0004321}
        if ele:
            c["alt"] = 12.3 + i * 0.7
        if t:
            c["t"] = i * 1500
        out.append(c)
    return out


def gpx_bytes(tid, cs, recorded=True):
    return dk.build_gpx(tour(tid, recorded), cs).encode()


def write_route(d, tid, cs=None, surfaces=None, recorded=True):
    """{tid}.json (+ {tid}.gpx when cs) like process_tour writes them."""
    os.makedirs(d, exist_ok=True)
    if cs:
        with open(os.path.join(d, f"{tid}.gpx"), "wb") as f:
            f.write(gpx_bytes(tid, cs, recorded))
    raw = {"tour": tour(tid, recorded), "likes": 3, "comments": 1,
           "has_track": bool(cs)}
    if surfaces is not None:
        raw["surfaces"] = surfaces
    with open(os.path.join(d, f"{tid}.json"), "w") as f:
        f.write(json.dumps(raw, indent=2))


def files_of(d):
    """Files in d, without the per-part .lock files."""
    return sorted(n for n in os.listdir(d) if not n.endswith(".lock")) \
        if os.path.isdir(d) else []


def row_fn(tid, data, end):
    return dk.row_from_json(tid, data, end)


def dying_row_fn(tid, data, end):
    os._exit(3)                       # a worker that dies mid-part


def xz_bytes(data):
    return lzma.compress(data, format=lzma.FORMAT_XZ)


class CodecTest(unittest.TestCase):
    def roundtrip(self, data, kind):
        k, payload = ka.encode_gpx(data)
        self.assertEqual(k, kind)
        self.assertEqual(ka.decode_gpx(k, payload), data)
        return payload

    def test_points_with_ele_and_time(self):
        data = gpx_bytes(1, coords(50))
        payload = self.roundtrip(data, ka.KIND_POINTS)
        self.assertLess(len(payload), len(data) / 5)
        self.assertIn(b"<time>2022-12-28T11:35:23Z</time>", data)

    def test_points_without_ele_or_time(self):
        self.roundtrip(gpx_bytes(2, coords(9, ele=False), recorded=False),
                       ka.KIND_POINTS)
        self.roundtrip(gpx_bytes(3, coords(9, t=False)), ka.KIND_POINTS)

    def test_mixed_flags_and_negative_coords(self):
        cs = coords(6, lat=-33.8567844, lng=-151.2152967)
        cs[2].pop("alt")
        cs[4].pop("t")
        cs.append({"lat": -0.1234567, "lng": 0.0000001, "alt": -3.5, "t": 9000})
        self.roundtrip(gpx_bytes(4, cs), ka.KIND_POINTS)

    def test_no_points(self):
        self.roundtrip(gpx_bytes(5, [{"lat": None, "lng": 1.0}]), ka.KIND_POINTS)

    def test_negative_zero_falls_back_to_raw(self):
        cs = coords(3)
        cs.append({"lat": -0.00000001, "lng": 10.0})      # formats as -0.0000000
        data = gpx_bytes(6, cs)
        self.assertIn(b'lat="-0.0000000"', data)
        self.roundtrip(data, ka.KIND_RAW)

    def test_foreign_gpx_and_bad_utf8_fall_back_to_raw(self):
        self.roundtrip(b"<gpx><trk><trkseg><trkpt lat='1' lon='2'/></trkseg></trk></gpx>",
                       ka.KIND_RAW)
        self.roundtrip(b"\xff\xfe not utf8", ka.KIND_RAW)
        self.roundtrip(gpx_bytes(7, coords(3)).replace(b"\n", b"\r\n"), ka.KIND_RAW)

    def test_end_point_from_record_and_file_tail(self):
        cs = coords(7)
        data = gpx_bytes(8, cs)
        want = (float(f"{cs[-1]['lat']:.7f}"), float(f"{cs[-1]['lng']:.7f}"))
        self.assertEqual(ka.gpx_end(*ka.encode_gpx(data)), want)
        self.assertEqual(ka.gpx_end(ka.KIND_RAW, data), want)
        self.assertEqual(dk._last_coord(cs), want)
        with tempfile.NamedTemporaryFile(suffix=".gpx") as f:
            f.write(data)
            f.flush()
            self.assertEqual(ka.gpx_file_end(f.name, tail=300), want)
        self.assertIsNone(ka.gpx_file_end("/nonexistent.gpx"))
        self.assertIsNone(ka.gpx_end(*ka.encode_gpx(gpx_bytes(9, []))))

    def test_unknown_kind(self):
        with self.assertRaises(ka.ArchiveError):
            ka.decode_gpx(7, b"")


class StreamTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "a.xz")

    def write(self, data):
        with open(self.path, "wb") as f:
            f.write(data)

    def records(self):
        return list(ka.iter_gpx_records(self.path))

    def test_reads_records_and_clean_end(self):
        rec = ka._record_bytes(300, ka.KIND_RAW, b"x" * 200)
        self.write(xz_bytes(ka.MAGIC + rec + ka._record_bytes(5, 1, b"")))
        self.assertEqual(self.records(), [(300, 0, b"x" * 200), (5, 1, b"")])

    def test_bad_magic(self):
        self.write(xz_bytes(b"junk"))
        with self.assertRaises(ka.ArchiveError):
            self.records()

    def test_truncated_record(self):
        self.write(xz_bytes(ka.MAGIC + ka._record_bytes(7, 0, b"abcdef")[:-2]))
        with self.assertRaises(ka.ArchiveError):
            self.records()

    def test_truncated_xz_stream_is_an_error_not_a_short_archive(self):
        data = xz_bytes(ka.MAGIC + b"".join(
            ka._record_bytes(i, 0, os.urandom(500)) for i in range(50)))
        for cut in (len(data) // 3, len(data) // 2, len(data) - 20):
            self.write(data[:cut])
            with self.assertRaises(ka.ArchiveError):
                self.records()

    def test_unexpected_tar_member(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            ti = tarfile.TarInfo("notes.txt")
            ti.size = 2
            tar.addfile(ti, io.BytesIO(b"hi"))
        self.write(xz_bytes(buf.getvalue()))
        with self.assertRaises(ka.ArchiveError):
            list(ka.iter_json_members(self.path))

    def test_id_set(self):
        ids = dk._IdSet()
        self.assertTrue(ids.add(1_517_175_123))
        self.assertFalse(ids.add(1_517_175_123))
        self.assertTrue(ids.add(0))
        self.assertTrue(ids.add(1_517_175_124))


class ArchivePartTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.part = os.path.join(self.root, "part_0")
        for i in range(30):
            write_route(self.part, 1000 + i, coords(3 + i) if i % 5 else None,
                        surfaces=[{"from": 0, "to": 4, "element": "sf#asphalt"},
                                  {"from": 4, "to": 5, "element": "sf#gravel"}])
        self.before = {n: open(os.path.join(self.part, n), "rb").read()
                       for n in files_of(self.part)}
        p = mock.patch.object(ka, "MIN_FREE_BYTES", 0)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def assert_part_intact(self):
        self.assertEqual(files_of(self.part), sorted(self.before))
        for n, data in self.before.items():
            with open(os.path.join(self.part, n), "rb") as f:
                self.assertEqual(f.read(), data, n)
        self.assertEqual(files_of(self.root), ["part_0"])   # no archive or tmp left

    def test_archives_verifies_and_deletes(self):
        status, rows = ka.archive_part(self.part, row_fn)
        self.assertEqual(status, "archived")
        self.assertFalse(os.path.exists(self.part))
        self.assertEqual(files_of(self.root), ["part_0.gpx.xz", "part_0.json.tar.xz"])
        self.assertEqual(len(rows), 30)
        # every file comes back byte for byte
        got = {f"{tid}.gpx": ka.decode_gpx(k, p)
               for tid, k, p in ka.iter_gpx_records(self.part + ka.GPX_SUFFIX)}
        got.update({f"{tid}.json": d
                    for tid, d in ka.iter_json_members(self.part + ka.JSON_SUFFIX)})
        self.assertEqual(got, self.before)
        by_id = {r["id"]: r for r in rows}
        cs = coords(3 + 1)
        self.assertEqual((by_id[1001]["end_lat"], by_id[1001]["end_lng"]),
                         dk._last_coord(cs))
        self.assertIsNone(by_id[1000]["end_lat"])            # no track
        self.assertEqual((by_id[1001]["paved_pct"], by_id[1001]["unpaved_pct"]),
                         (80.0, 20.0))
        self.assertEqual(ka.rows_from_archive(self.part, row_fn), rows)

    def test_rows_from_folder_match_rows_from_archive(self):
        folder_rows = ka.rows_from_folder(self.part, row_fn)
        _, rows = ka.archive_part(self.part, row_fn)
        self.assertEqual(sorted(folder_rows, key=lambda r: r["id"]), rows)

    def test_refuses_unexpected_file(self):
        with open(os.path.join(self.part, "1005.json.tmp.1.2"), "w") as f:
            f.write("x")
        self.before["1005.json.tmp.1.2"] = b"x"
        with self.assertRaises(ka.ArchiveError):
            ka.archive_part(self.part, row_fn)
        self.assert_part_intact()

    def test_refuses_low_disk(self):
        with mock.patch.object(ka, "free_bytes", return_value=10 * 2**30), \
                mock.patch.object(ka, "MIN_FREE_BYTES", 50 * 2**30):
            with self.assertRaises(ka.ArchiveError):
                ka.archive_part(self.part, row_fn)
        self.assert_part_intact()

    def test_refuses_corrupted_archive(self):
        real = ka.verify_archive

        def flip_then_verify(part_dir, json_sha, gpx_sha, g, j):
            for tid in gpx_sha:                    # corrupt one GPX record hash
                gpx_sha[tid] = b"\0" * 32
                break
            return real(part_dir, json_sha, gpx_sha, g, j)

        with mock.patch.object(ka, "verify_archive", flip_then_verify):
            with self.assertRaises(ka.ArchiveError):
                ka.archive_part(self.part, row_fn)
        self.assert_part_intact()

    def test_refuses_truncated_archive_file(self):
        real = ka.verify_archive

        def truncate_then_verify(part_dir, json_sha, gpx_sha, g, j):
            with open(g, "r+b") as f:
                f.truncate(os.path.getsize(g) // 2)
            return real(part_dir, json_sha, gpx_sha, g, j)

        with mock.patch.object(ka, "verify_archive", truncate_then_verify):
            with self.assertRaises(ka.ArchiveError):
                ka.archive_part(self.part, row_fn)
        self.assert_part_intact()

    def test_stop_keeps_folder(self):
        status, rows = ka.archive_part(self.part, row_fn, should_stop=lambda: True)
        self.assertEqual((status, rows), ("stopped", None))
        self.assert_part_intact()

    def leave(self, *names, change=None):
        """Recreate the folder with some original files (a delete that was cut)."""
        os.makedirs(self.part, exist_ok=True)
        for n in names:
            with open(os.path.join(self.part, n), "wb") as f:
                f.write(change if change is not None else self.before[n])

    def test_resume_after_partial_delete(self):
        ka.archive_part(self.part, row_fn)
        self.leave("1003.json", "1003.gpx", "1004.json")
        status, _ = ka.archive_part(self.part, row_fn)
        self.assertEqual(status, "resumed")
        self.assertFalse(os.path.exists(self.part))

    def test_resume_refuses_routes_not_in_archive(self):
        ka.archive_part(self.part, row_fn)
        write_route(self.part, 9999, coords(4))
        with self.assertRaises(ka.ArchiveError):
            ka.archive_part(self.part, row_fn)
        self.assertEqual(files_of(self.part), ["9999.gpx", "9999.json"])

    def test_resume_refuses_changed_content(self):
        ka.archive_part(self.part, row_fn)
        self.leave("1003.json", change=b"{}")
        with self.assertRaises(ka.ArchiveError):
            ka.archive_part(self.part, row_fn)
        self.assertEqual(files_of(self.part), ["1003.json"])

    def test_lone_archive_is_overwritten_not_deleted_first(self):
        for suffix in (ka.JSON_SUFFIX, ka.GPX_SUFFIX):       # crash between renames
            with open(self.part + suffix, "wb") as f:
                f.write(b"junk")
            status, _ = ka.archive_part(self.part, row_fn)
            self.assertEqual(status, "archived")
            self.assertEqual(len(list(ka.iter_gpx_records(self.part + ka.GPX_SUFFIX))), 24)
            self.assertEqual(len(list(ka.iter_json_members(self.part + ka.JSON_SUFFIX))), 30)
            for n in os.listdir(self.root):
                if n.endswith(".xz"):
                    os.remove(os.path.join(self.root, n))
            self.leave(*self.before)

    def test_stat_error_on_archive_is_not_taken_as_missing(self):
        ka.archive_part(self.part, row_fn)
        self.leave("1003.json")
        real = os.stat

        def flaky(p, *a, **kw):
            if str(p).endswith(".xz"):
                raise OSError(errno.EIO, "I/O error", p)
            return real(p, *a, **kw)

        with mock.patch.object(ka.os, "stat", flaky):
            with self.assertRaises(OSError):
                ka.archive_part(self.part, row_fn)
        self.assertTrue(ka.is_archived(self.part))
        self.assertEqual(files_of(self.part), ["1003.json"])

    def test_part_lock_blocks_second_archiver(self):
        with ka._PartLock(self.part):
            with self.assertRaises(ka.ArchiveError):
                ka.archive_part(self.part, row_fn)
        self.assert_part_intact()
        self.assertEqual(ka.archive_part(self.part, row_fn)[0], "archived")

    def test_many_chunks_and_workers(self):
        with mock.patch.object(ka, "CHUNK", 3), mock.patch.object(ka, "WORKERS", 2), \
                mock.patch.object(ka, "WINDOW", 1):
            folder_rows = ka.rows_from_folder(self.part, row_fn)
            status, rows = ka.archive_part(self.part, row_fn)
        self.assertEqual(status, "archived")
        self.assertEqual([r["id"] for r in rows], list(range(1000, 1030)))
        self.assertEqual(sorted(folder_rows, key=lambda r: r["id"]), rows)

    def test_multi_block_xz_reads_back(self):
        with mock.patch.object(ka, "XZ_LEVEL", "--block-size=4KiB"):
            self.assertEqual(ka.archive_part(self.part, row_fn)[0], "archived")
        self.assertEqual(len(ka.rows_from_archive(self.part, row_fn)), 30)

    def test_dead_worker_fails_instead_of_hanging(self):
        with self.assertRaises(Exception):
            ka.archive_part(self.part, dying_row_fn)
        self.assert_part_intact()

    def test_xz_failure_keeps_folder(self):
        with mock.patch.object(ka, "XZ_LEVEL", "--no-such-option"):
            with self.assertRaises((ka.ArchiveError, OSError)):
                ka.archive_part(self.part, row_fn)
        self.assert_part_intact()

    def test_refuses_archive_that_is_not_small(self):
        with mock.patch.object(ka, "RATIO_CHECK_MIN_BYTES", 0), \
                mock.patch.object(ka, "MAX_ARCHIVE_RATIO", 0.001):
            with self.assertRaises(ka.ArchiveError):
                ka.archive_part(self.part, row_fn)
        self.assert_part_intact()

    def test_refuses_empty_folder(self):
        empty = os.path.join(self.root, "part_9")
        os.makedirs(empty)
        with self.assertRaises(ka.ArchiveError):
            ka.archive_part(empty, row_fn)
        self.assertTrue(os.path.isdir(empty))


class MergeTest(unittest.TestCase):
    PATHS = ("ROUTES_DIR", "INDEX_CSV", "INDEX_CACHE_DIR", "PARTS_DIR",
             "CLAIMS_DIR", "COMPLETED_FILE", "MERGE_LOCK")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        r = self.routes = self._tmp.name
        values = (r, os.path.join(r, "index.csv"), os.path.join(r, "index_cache"),
                  os.path.join(r, "index_parts"), os.path.join(r, ".claims"),
                  os.path.join(r, ".completed"), os.path.join(r, ".merge.lock"))
        for name, v in zip(self.PATHS, values):
            p = mock.patch.object(dk, name, v)
            p.start()
            self.addCleanup(p.stop)
        for name, v in (("SHARD_SIZE", 4), ("BLOCK_SIZE", 1000), ("START_ID", 0)):
            p = mock.patch.object(dk, name, v)
            p.start()
            self.addCleanup(p.stop)
        for obj, name, v in ((ka, "MIN_FREE_BYTES", 0), (dk, "_failed_parts", set()),
                             (dk, "ARCHIVE_BUDGET", 3600)):
            p = mock.patch.object(obj, name, v)
            p.start()
            self.addCleanup(p.stop)
        self.tracks = {}
        # part_0 + part_1 full, part_2 live; 2 loose routes; 1001 also loose (dup)
        for n, ids in ((0, range(1000, 1004)), (1, range(2000, 2004)), (2, [3000])):
            for tid in ids:
                self.add(os.path.join(r, f"part_{n}"), tid)
        for tid in (4000, 4001):
            self.add(r, tid)
        dup = coords(2, lat=1.0, lng=2.0)                  # 1001 again, newer copy
        write_route(r, 1001, dup, surfaces=[{"from": 0, "to": 1, "element": "sf#gravel"}])
        self.tracks[1001] = dk._last_coord(dup)            # the newest copy wins

    def tearDown(self):
        self._tmp.cleanup()

    def add(self, d, tid):
        cs = coords(3 + tid % 7, lat=34 + tid / 1e4)
        write_route(d, tid, cs, surfaces=[{"from": 0, "to": 1, "element": "sf#gravel"}])
        self.tracks[tid] = dk._last_coord(cs)

    def index(self):
        with open(dk.INDEX_CSV, newline="") as f:
            return list(csv.DictReader(f))

    def p(self, *rel):
        return os.path.join(self.routes, *rel)

    def test_archives_full_parts_and_writes_index_with_end_points(self):
        dk.merge_pass()
        self.assertFalse(os.path.isdir(self.p("part_0")))
        self.assertFalse(os.path.isdir(self.p("part_1")))
        self.assertTrue(ka.is_archived(self.p("part_0")))
        self.assertTrue(os.path.isdir(self.p("part_2")))      # highest stays
        rows = self.index()
        self.assertEqual(sorted(int(r["id"]) for r in rows),
                         sorted(self.tracks))                 # dup 1001 once
        for r in rows:
            self.assertEqual((float(r["end_lat"]), float(r["end_lng"])),
                             self.tracks[int(r["id"])], r["id"])
            self.assertEqual(r["unpaved_pct"], "100.0")
        self.assertEqual(list(rows[0]), dk.CSV_FIELDS)

    def test_reset_index_rebuilds_same_index_from_archives(self):
        dk.merge_pass()
        first = self.index()
        dk.reset_index()
        self.assertFalse(os.path.exists(dk.INDEX_CSV))
        dk.merge_pass()
        self.assertEqual(self.index(), first)

    def test_live_part_cache_grows(self):
        dk.merge_pass()
        self.add(self.p("part_2"), 3001)
        dk.merge_pass()
        self.assertIn("3001", [r["id"] for r in self.index()])

    def test_loose_route_leaves_index_when_moved(self):
        dk.merge_pass()
        os.remove(self.p("4001.json"))
        os.remove(self.p("4001.gpx"))
        dk.merge_pass()
        self.assertNotIn("4001", [r["id"] for r in self.index()])

    def test_archive_parts_option_limits_and_skips_index(self):
        with mock.patch("sys.argv", ["dk", "--archive-parts", "0-0"]):
            dk.main()
        self.assertTrue(ka.is_archived(self.p("part_0")))
        self.assertTrue(os.path.isdir(self.p("part_1")))
        self.assertFalse(os.path.exists(dk.INDEX_CSV))
        self.assertTrue(os.path.exists(self.p("index_cache", "part_0.csv")))

    def test_highest_shard_counts_archived_parts(self):
        dk.update_part_caches()
        self.assertEqual(dk._highest_shard(), 2)
        os.rename(self.p("part_2"), self.p("x"))
        self.assertEqual(dk._highest_shard(), 1)               # archive-only top

    def test_sharding_after_archive_tops_up_live_part(self):
        dk.update_part_caches()
        for tid in range(5000, 5003):
            self.add(self.routes, tid)
        with mock.patch.object(dk, "BLOCK_SIZE", 1):
            dk.shard_settled_files([(0, 10**9)])
        self.assertEqual(len([n for n in os.listdir(self.p("part_2"))
                              if n.endswith(".json")]), 4)
        self.assertTrue(os.path.isdir(self.p("part_3")))
        self.assertFalse(os.path.isdir(self.p("part_0")))      # not recreated

    def ids(self):
        return sorted(int(r["id"]) for r in self.index())

    def test_failed_archive_keeps_folder_and_index_complete(self):
        calls = []
        real = ka.archive_part

        def low_disk(*a, **kw):
            calls.append(a[0])
            with mock.patch.object(ka, "free_bytes", return_value=0), \
                    mock.patch.object(ka, "MIN_FREE_BYTES", 1):
                return real(*a, **kw)

        with mock.patch.object(ka, "archive_part", low_disk):
            self.assertFalse(dk.merge_pass())
            self.assertEqual(len(calls), 2)                  # part_0, part_1
            self.assertTrue(os.path.isdir(self.p("part_0")))
            self.assertEqual(self.ids(), sorted(self.tracks))
            self.add(self.p("part_0"), 1004)                 # stale-cache case
            dk.merge_pass()
            self.assertEqual(len(calls), 2)                  # not retried this run
        self.assertEqual(self.ids(), sorted(self.tracks))

    def test_resumed_part_rebuilds_partial_cache_from_archive(self):
        dk.merge_pass()
        full = self.index()
        gpx = dict((t, ka.decode_gpx(k, p)) for t, k, p in
                   ka.iter_gpx_records(self.p("part_0") + ka.GPX_SUFFIX))
        os.makedirs(self.p("part_0"))
        with open(self.p("part_0", "1002.gpx"), "wb") as f:   # cut delete leftover
            f.write(gpx[1002])
        with open(self.p("index_cache", "part_0.csv"), "w", newline="") as f:
            csv.writer(f).writerow(dk.CSV_FIELDS)            # partial cache
        dk.merge_pass()
        self.assertFalse(os.path.isdir(self.p("part_0")))
        self.assertEqual(self.index(), full)

    def test_bad_part_does_not_block_others(self):
        os.makedirs(self.p("part_9"))     # not contiguous -> ignored; use a real one
        os.rmdir(self.p("part_9"))
        with open(self.p("part_0", ".nfs0001"), "w") as f:
            f.write("x")
        dk.merge_pass()
        self.assertTrue(os.path.isdir(self.p("part_0")))      # refused, kept
        self.assertTrue(ka.is_archived(self.p("part_1")))     # later part still done
        self.assertTrue(os.path.exists(dk.INDEX_CSV))
        self.assertNotIn(1000, self.ids())                    # part_0 has no cache

    def test_corrupt_archive_does_not_block_others(self):
        dk.merge_pass()
        with open(self.p("part_0") + ka.JSON_SUFFIX, "r+b") as f:
            f.truncate(40)
        dk.reset_index()
        dk.merge_pass()
        self.assertIn(2000, self.ids())
        self.assertNotIn(1000, self.ids())

    def test_old_cache_header_is_rebuilt(self):
        dk.merge_pass()
        full = self.index()
        with open(self.p("index_cache", "part_1.csv"), "w", newline="") as f:
            csv.writer(f).writerow(dk.CSV_FIELDS[:-4])
        dk.merge_pass()
        self.assertEqual(self.index(), full)

    def test_budget_archives_backlog_over_passes(self):
        with mock.patch.object(dk, "ARCHIVE_BUDGET", 0):
            self.assertTrue(dk.merge_pass())                  # more parts left
            self.assertFalse(os.path.exists(dk.INDEX_CSV))    # waits for backlog
            with mock.patch("sys.argv", ["dk", "--merge-once"]):
                dk.main()
        self.assertTrue(ka.is_archived(self.p("part_1")))
        self.assertEqual(self.ids(), sorted(self.tracks))

    def test_rows_cached_during_backlog_reach_existing_index(self):
        with mock.patch.object(ka, "free_bytes", return_value=0), \
                mock.patch.object(ka, "MIN_FREE_BYTES", 1):
            dk.merge_pass()                           # index.csv, nothing archived
        dk._failed_parts.clear()
        self.add(self.routes, 7777)
        with mock.patch.object(dk, "ARCHIVE_BUDGET", 0):
            while dk.merge_pass():
                pass
        self.assertIn(7777, self.ids())
        self.assertEqual(self.ids(), sorted(self.tracks))

    def test_stop_leaves_everything(self):
        with mock.patch.object(dk, "_stop", True):
            self.assertFalse(dk.merge_pass())
        self.assertTrue(os.path.isdir(self.p("part_0")))
        self.assertFalse(os.path.exists(dk.INDEX_CSV))

    def test_reset_removes_index_cache(self):
        dk.merge_pass()
        with open(self.p("filter_cache.csv"), "w") as f:
            f.write("old")
        dk.reset_index()
        self.assertFalse(os.path.exists(self.p("index_cache")))
        self.assertFalse(os.path.exists(self.p("filter_cache.csv")))
        self.assertTrue(ka.is_archived(self.p("part_0")))
        dk.merge_pass()
        dk.reset()
        self.assertFalse(os.path.exists(self.p("index_cache")))

    def test_duplicate_across_parts_newest_part_wins(self):
        newer = coords(3, lat=-10.0, lng=-20.0)
        write_route(self.p("part_2"), 1002, newer)
        dk.merge_pass()
        row = next(r for r in self.index() if r["id"] == "1002")
        self.assertEqual((float(row["end_lat"]), float(row["end_lng"])),
                         dk._last_coord(newer))
        self.assertEqual(self.ids(), sorted(self.tracks))

    def test_cache_write_failure_after_archive_is_rebuilt(self):
        real = dk._write_rows
        failed = []

        def fail_once(path, rows):
            if path.endswith("part_0.csv") and not failed:
                failed.append(path)
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(path, rows)

        # a partial cache left from the part's live days
        dk._write_rows(dk._cache_path("part_0"),
                       ka.rows_from_folder(self.p("part_0"), dk.row_from_json)[:1])
        with mock.patch.object(dk, "_write_rows", fail_once):
            dk.merge_pass()                        # part_0 archived, cache write fails
        self.assertTrue(failed)
        self.assertTrue(ka.is_archived(self.p("part_0")))
        self.assertFalse(os.path.isdir(self.p("part_0")))
        dk._failed_parts.clear()                   # a restart
        dk.merge_pass()
        self.assertEqual(self.ids(), sorted(self.tracks))

    def test_signal_during_archive_is_a_stop_not_a_failure(self):
        def killed(*a, **kw):
            dk._stop = True
            raise BrokenPipeError(32, "Broken pipe")

        with mock.patch.object(dk, "_stop", False), \
                mock.patch.object(ka, "archive_part", killed):
            self.assertEqual(dk._update_part(0, 2), "stopped")
        self.assertNotIn(0, dk._failed_parts)
        self.assertFalse(os.path.exists(self.p("index_cache", "part_0.csv")))
        self.assertTrue(os.path.isdir(self.p("part_0")))

    def test_filter_routes_reads_index(self):
        dk.merge_pass()
        routes, total, no_surface = filter_routes.load_routes(
            self.routes, lambda r: r["unpaved_pct"] >= 50)
        self.assertEqual((len(routes), total, no_surface), (len(self.tracks),) * 2 + (0,))
        r = next(x for x in routes if x["id"] == 1002)
        self.assertEqual((r["end_lat"], r["end_lng"]), self.tracks[1002])
        self.assertAlmostEqual(r["distance_km"], 12.3456)



class RecordTest(unittest.TestCase):
    def test_record_from_saved_has_end_and_surfaces(self):
        with tempfile.TemporaryDirectory() as d:
            cs = coords(4)
            write_route(d, 77, cs, surfaces=[{"from": 0, "to": 3, "element": "sf#paved"},
                                             {"from": 3, "to": 4, "element": "sf#sand"}])
            rec = dk.record_from_saved(77, os.path.join(d, "77.json"))
            self.assertEqual((rec["end_lat"], rec["end_lng"]), dk._last_coord(cs))
            self.assertEqual((rec["paved_pct"], rec["unpaved_pct"]), (75.0, 25.0))
            write_route(d, 78)
            rec = dk.record_from_saved(78, os.path.join(d, "78.json"))
            self.assertIsNone(rec["end_lat"])
            self.assertIsNone(rec["paved_pct"])

    def test_process_tour_record(self):
        cs = coords(5)
        surfaces = [{"from": 0, "to": 1, "element": "sf#asphalt"}]

        def fetch(url):
            if url.endswith("/coordinates"):
                return 200, {"items": cs}
            if url.endswith("/surfaces"):
                return 200, {"items": surfaces}
            if url.endswith("/way_types"):
                return 200, {"items": []}
            return 200, tour(55, recorded=False)

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(dk, "ROUTES_DIR", d), \
                mock.patch.object(dk, "fetch", fetch), \
                mock.patch.object(dk, "count_total", return_value=2):
            out = dk.process_tour(55)
            saved = dk.record_from_saved(55, os.path.join(d, "55.json"))
        rec = out["record"]
        self.assertEqual((rec["end_lat"], rec["end_lng"]), dk._last_coord(cs))
        self.assertEqual(rec["paved_pct"], 100.0)
        self.assertNotIn("matched_surface", rec)
        self.assertEqual({k: rec[k] for k in dk.CSV_FIELDS},
                         {k: saved[k] for k in dk.CSV_FIELDS})


if __name__ == "__main__":
    unittest.main()
