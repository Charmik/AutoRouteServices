#!/usr/bin/env python3
"""Unit tests for download_komoot.shard_settled_files (stdlib unittest, no deps).

Semantics under test:
  - each move operation handles exactly one BLOCK_SIZE batch (gathered by a
    streaming early-exit scan); a smaller remainder stays flat until it grows;
  - a part_N dir holds up to SHARD_SIZE routes, then a new part_N+1 opens;
  - eligibility is by .completed block membership, or - when .completed is empty -
    everything from START_ID up (bulk-migration fallback).

Tests use small sizes: BLOCK_SIZE=10 (move unit), SHARD_SIZE=100 (part cap).

Run: python3 -m unittest test_sharding -v
"""
import os
import tempfile
import unittest

import download_komoot as dk


def touch(path, text="{}"):
    with open(path, "w") as f:
        f.write(text)


class ShardSettledFilesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.routes = self._tmp.name
        self._saved = (dk.ROUTES_DIR, dk.SHARD_SIZE, dk.BLOCK_SIZE, dk.START_ID)
        dk.ROUTES_DIR = self.routes
        dk.BLOCK_SIZE = 10       # move unit
        dk.SHARD_SIZE = 100      # part_N capacity (10 batches per part)
        dk.START_ID = 0          # so empty-completed treats all ids as settled

    def tearDown(self):
        dk.ROUTES_DIR, dk.SHARD_SIZE, dk.BLOCK_SIZE, dk.START_ID = self._saved
        self._tmp.cleanup()

    def make_route(self, tid, gpx=True):
        touch(os.path.join(self.routes, f"{tid}.json"))
        if gpx:
            touch(os.path.join(self.routes, f"{tid}.gpx"))

    def make_routes(self, base, n, gpx=True):
        for i in range(n):
            self.make_route(base + i, gpx=gpx)

    def make_empty_shards(self, upto):
        for i in range(upto + 1):
            os.makedirs(os.path.join(self.routes, f"{dk.SHARD_PREFIX}{i}"), exist_ok=True)

    def json_count(self, part):
        d = os.path.join(self.routes, f"{dk.SHARD_PREFIX}{part}")
        return len([n for n in os.listdir(d) if n.endswith(".json")]) if os.path.isdir(d) else 0

    def flat_json_count(self):
        return len([n for n in os.listdir(self.routes)
                    if n.endswith(".json") and n[:-5].isdigit()])

    def exists(self, *rel):
        return os.path.exists(os.path.join(self.routes, *rel))

    ALL = [(0, 10_000_000)]   # completed range covering the test ids

    def test_moves_in_block_batches_remainder_flat(self):
        # 25 settled -> two batches of 10 move into part_0, 5 remain flat
        self.make_routes(1000, 25, gpx=False)
        moved = dk.shard_settled_files(self.ALL)
        self.assertEqual(moved, 20)
        self.assertEqual(self.json_count(0), 20)
        self.assertEqual(self.flat_json_count(), 5)
        self.assertFalse(os.path.isdir(os.path.join(self.routes, "part_1")))

    def test_fewer_than_block_moves_nothing(self):
        self.make_routes(1000, 9, gpx=False)
        self.assertEqual(dk.shard_settled_files(self.ALL), 0)
        self.assertFalse(os.path.isdir(os.path.join(self.routes, "part_0")))
        self.assertEqual(self.flat_json_count(), 9)

    def test_exactly_one_block(self):
        self.make_routes(1000, 10, gpx=False)
        self.assertEqual(dk.shard_settled_files(self.ALL), 10)
        self.assertEqual(self.json_count(0), 10)
        self.assertEqual(self.flat_json_count(), 0)

    def test_rolls_to_new_part_at_shard_size(self):
        # 215 settled -> 21 batches (210) move; part_0=100, part_1=100, part_2=10
        self.make_routes(1000, 215, gpx=False)
        moved = dk.shard_settled_files(self.ALL)
        self.assertEqual(moved, 210)
        self.assertEqual(self.json_count(0), 100)
        self.assertEqual(self.json_count(1), 100)
        self.assertEqual(self.json_count(2), 10)
        self.assertFalse(os.path.isdir(os.path.join(self.routes, "part_3")))
        self.assertEqual(self.flat_json_count(), 5)

    def test_tops_up_partial_highest_then_rolls(self):
        # contiguous part_0,part_1 (empty) + part_2 with 90; add 25 settled ->
        # part_2 fills to 100, part_3 gets 10, 5 stay flat
        self.make_empty_shards(1)
        os.makedirs(os.path.join(self.routes, "part_2"))
        for i in range(90):
            touch(os.path.join(self.routes, "part_2", f"{9_000_000 + i}.json"))
        self.make_routes(1000, 25, gpx=False)
        moved = dk.shard_settled_files(self.ALL)
        self.assertEqual(moved, 20)
        self.assertEqual(self.json_count(2), 100)
        self.assertEqual(self.json_count(3), 10)
        self.assertEqual(self.flat_json_count(), 5)

    def test_only_completed_blocks_are_eligible(self):
        # block 100 (ids 1000-1014) completed; block 200 (2000-2014) not
        self.make_routes(1000, 15, gpx=False)
        self.make_routes(2000, 15, gpx=False)
        moved = dk.shard_settled_files([(100, 100)])   # block = id // BLOCK_SIZE(10)
        self.assertEqual(moved, 10)
        self.assertTrue(self.exists("part_0", "1000.json"))
        self.assertTrue(self.exists("2000.json"))       # not-completed stays flat
        self.assertFalse(self.exists("part_0", "2000.json"))

    def test_gpx_follows_json_and_json_only_ok(self):
        self.make_routes(1000, 9, gpx=True)
        self.make_route(1009, gpx=False)                # 10th route has no track
        moved = dk.shard_settled_files(self.ALL)
        self.assertEqual(moved, 10)
        self.assertTrue(self.exists("part_0", "1000.gpx"))
        self.assertTrue(self.exists("part_0", "1009.json"))
        self.assertFalse(self.exists("part_0", "1009.gpx"))

    def test_migration_fallback_empty_completed(self):
        # no .completed -> everything from START_ID(0) up is settled
        self.make_routes(1000, 25, gpx=False)
        moved = dk.shard_settled_files([])
        self.assertEqual(moved, 20)
        self.assertEqual(self.json_count(0), 20)
        self.assertEqual(self.flat_json_count(), 5)

    def test_empty_completed_below_start_id_waits(self):
        dk.START_ID = 10_000_000
        self.make_routes(1000, 25, gpx=False)           # ids well below START_ID
        self.assertEqual(dk.shard_settled_files([]), 0)
        self.assertEqual(self.flat_json_count(), 25)

    def test_second_call_holds_sub_block_remainder(self):
        self.make_routes(1000, 25, gpx=True)
        self.assertEqual(dk.shard_settled_files(self.ALL), 20)
        self.assertEqual(dk.shard_settled_files(self.ALL), 0)   # 5 left < BLOCK_SIZE
        self.assertEqual(self.flat_json_count(), 5)

    def test_ignores_index_csv_and_non_numeric_json(self):
        touch(os.path.join(self.routes, "index.csv"), "id\n")
        touch(os.path.join(self.routes, "notanid.json"))
        self.make_routes(1000, 10, gpx=False)
        moved = dk.shard_settled_files(self.ALL)
        self.assertEqual(moved, 10)
        self.assertTrue(self.exists("index.csv"))
        self.assertTrue(self.exists("notanid.json"))


if __name__ == "__main__":
    unittest.main()
