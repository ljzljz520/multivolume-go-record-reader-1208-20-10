"""Library/store behavior and the special adjacent-pair isolation scenario."""

import json
import tempfile
import unittest
from pathlib import Path

from qipu.fixtures import (
    SAME_BLACK,
    SAME_RED,
    build_corpus_ten_volumes,
    build_special_pair,
)
from qipu.parser import parse_all
from qipu.store import Library
from qipu.errors import UnknownRef


class TenVolumesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.corpus = build_corpus_ten_volumes()
        self.lib = Library(self.root / "lib10")
        self.result = self.lib.ingest_bytes(self.corpus, source="test")

    def tearDown(self):
        self.tmp.cleanup()

    def test_ten_indexes_and_restarted_numbering(self):
        self.assertEqual(len(self.result.commits), 10)
        files = sorted(p.name for p in self.lib.volume_index_dir.glob("vol-*.index.json"))
        self.assertEqual(files, [f"vol-{v:04d}.index.json" for v in range(1, 11)])
        for v in range(1, 11):
            idx = self.lib.get_volume_index(v)
            self.assertEqual([g["game_no"] for g in idx["games"]], [1, 2, 3, 4, 5])

    def test_same_opponent_name_hits_all_ten_volumes(self):
        hits = self.lib.search(SAME_RED, limit=100)
        vols = sorted({h.volume_no for h in hits})
        self.assertEqual(vols, list(range(1, 11)))
        pair_hits = self.lib.search(SAME_BLACK, limit=100)
        self.assertEqual(sorted({h.volume_no for h in pair_hits}), list(range(1, 11)))

    def test_separator_text_does_not_create_volumes(self):
        self.assertEqual(len(self.lib.list_volumes()), 10)
        hits = self.lib.search("QVB", limit=50)
        self.assertTrue(hits)

    def test_click_lands_on_first_move(self):
        hit = next(h for h in self.lib.search(SAME_RED) if h.volume_no == 3)
        target = self.lib.resolve_click(hit.ref, 1)
        self.assertEqual((target.volume_no, target.paper_page, target.game_no, target.move_no),
                         (3, self.lib.get_volume_index(3)["games"][0]["paper_page"], 1, 1))


class AdjacentPairIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pair = build_special_pair()
        self.ref = parse_all(self.pair.combined)
        self.lib = Library(self.root / "libpair")

    def tearDown(self):
        self.tmp.cleanup()

    def test_pause_secondary_route_isolation_and_final_coordinates(self):
        session = self.lib.open_session(session_id="pair-live")
        session.feed(self.pair.combined[: self.pair.cut_before_boundary1])
        snap = session.preview()
        self.assertEqual(snap.open_volume_nos, [1])
        self.assertEqual([c["ref"] for c in snap.closed_games],
                         ["v0001-g0001", "v0001-g0002", "v0001-g0003", "v0001-g0004"])
        self.assertEqual(self.lib.list_volumes(), [])

        for hint in self.pair.secondary_route:
            session.push_route_event(hint["kind"], **{k: v for k, v in hint.items() if k != "kind"})
        self.assertFalse(self.lib.ref_exists("v0002-g0001"))
        self.assertEqual(self.lib.search("周鹤鸣"), [])
        with self.assertRaises(UnknownRef):
            self.lib.create_pin("draft:pair-live:v0001:g0004", "v0002-g0001")

        remainder = self.pair.combined[self.pair.cut_before_boundary1:]
        for i in range(0, len(remainder), 5):
            session.feed(remainder[i:i + 5])

        self.assertEqual([v["volume_no"] for v in self.lib.list_volumes()], [1, 2])
        e1, e2 = self.pair.expected["vol1_last"], self.pair.expected["vol2_first"]
        c1 = self.lib.resolve_click(e1["ref"], 5)
        c2 = self.lib.resolve_click(e2["ref"], 5)
        self.assertEqual((c1.volume_no, c1.paper_page, c1.game_no, c1.move_no, c1.move_text),
                         (1, 22, 4, 5, "炮八平七"))
        self.assertEqual((c2.volume_no, c2.paper_page, c2.game_no, c2.move_no, c2.move_text),
                         (2, 31, 1, 5, "炮八平七"))
        self.assertNotEqual(c1.offset, c2.offset)

        # Divergence at move 7.
        self.assertEqual(self.lib.resolve_click(e1["ref"], 7).move_text, "车一进一")
        self.assertEqual(self.lib.resolve_click(e2["ref"], 7).move_text, "兵七进一")

        # Pin + comparison is read-only with respect to the index.
        refs_before = self.lib.all_refs()
        pin = self.lib.create_pin(e1["ref"], e2["ref"], target_move=5)
        cmp = self.lib.compare_openings(e1["ref"], e2["ref"])
        self.assertEqual(cmp["common_opening_moves"], 6)
        self.assertFalse(cmp["pairs"][6]["same"])
        self.assertEqual(self.lib.all_refs(), refs_before)
        self.assertEqual(self.lib.resolve_pin(pin["pin_id"])["target"]["paper_page"], 31)

        # Retransmitted boundaries: exactly one new v2 index, refs frozen.
        index_before = {p.name: p.read_bytes() for p in self.lib.volume_index_dir.glob("vol-*.json")}
        for frame in (self.pair.boundary1, self.pair.boundary2,
                      self.pair.boundary1, self.pair.boundary2):
            session.feed(frame)
        session.finish()
        self.assertEqual(self.lib.all_refs(), refs_before)
        index_after = {p.name: p.read_bytes() for p in self.lib.volume_index_dir.glob("vol-*.json")}
        self.assertEqual(index_after, index_before)
        self.assertEqual(len(list(self.lib.volume_index_dir.glob("vol-0002*.index.json"))), 1)
        replay = [c for c in session.commits if c.reason == "idempotent-replay"]
        self.assertGreaterEqual(len(replay), 4)

        # Whole-stream re-ingest is a no-op.
        again = self.lib.ingest_bytes(self.pair.combined)
        self.assertTrue(all(c.reason == "idempotent-replay" for c in again.commits))
        self.assertEqual(self.lib.all_refs(), refs_before)

        # Draft quarantine file records the secondary route.
        hints_path = self.lib.draft_dir / "pair-live" / "hints.jsonl"
        self.assertTrue(hints_path.exists())
        lines = [json.loads(x) for x in hints_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual({h["kind"] for h in lines}, {"volume_header", "game_number"})


class StorePerformanceShapeTests(unittest.TestCase):
    def test_random_open_is_fast_on_small_store(self):
        import time
        with tempfile.TemporaryDirectory() as td:
            lib = Library(Path(td) / "lib")
            lib.ingest_bytes(build_corpus_ten_volumes())
            refs = list(lib.all_refs())
            for ref in refs[:10]:
                lib.open_game(ref)
            lat = []
            for ref in refs:
                t0 = time.perf_counter()
                lib.open_game(ref)
                lat.append((time.perf_counter() - t0) * 1000)
            lat.sort()
            p95 = lat[int(0.95 * (len(lat) - 1))]
            self.assertLess(p95, 85.0)


if __name__ == "__main__":
    unittest.main()
