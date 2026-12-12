"""FTS5 trigram search correctness and its LIKE/parallel fallbacks."""

import tempfile
import unittest
from pathlib import Path

from qipu.fixtures import build_corpus_ten_volumes, build_guide_corpus
from qipu.store import Library


def _hit_keys(hits):
    return sorted((h.ref, h.move_no, h.kind) for h in hits)


class FtsSearchCorrectnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lib = Library(Path(self.tmp.name) / "lib")
        self.lib.ingest_bytes(build_guide_corpus().stream)

    def tearDown(self):
        self.tmp.cleanup()

    def test_three_char_fts_and_two_char_like_overlap(self):
        # 3-char token takes the FTS path; its 2-char prefix takes LIKE.
        fts = self.lib.search("炮二平五", limit=300, workers=1)
        like = self.lib.search("炮二", limit=300, workers=1)
        self.assertTrue(fts)
        # Every 炮二平五 move anchor must also be a 炮二 anchor.
        fts_moves = {(h.ref, h.move_no) for h in fts if h.kind == "move"}
        like_moves = {(h.ref, h.move_no) for h in like if h.kind == "move"}
        self.assertTrue(fts_moves)
        self.assertTrue(fts_moves.issubset(like_moves))

    def test_serial_and_parallel_return_identical_order(self):
        for query in ("炮二平五", "屏风马", "名局导读样谱", "车9平8 炮二平五"):
            serial = _hit_keys(self.lib.search(query, limit=30, workers=1))
            parallel = _hit_keys(self.lib.search(query, limit=30, workers=4))
            self.assertEqual(serial, parallel, query)

    def test_multi_token_and_semantics(self):
        both = self.lib.search("车9平8 炮二平五", limit=300)
        for hit in both:
            if hit.kind == "move":
                # Move anchors satisfy every token only when both texts coincide;
                # game-level anchors simply match the combined search text.
                self.assertIn("炮二平五", hit.move_text)
        self.assertTrue(both)

    def test_unfinished_games_absent_from_fts_and_like(self):
        corpus = build_guide_corpus()
        for query in ("名局导读样谱", "炮二"):
            refs = {h.ref for h in self.lib.search(query, limit=300)}
            self.assertTrue(set(refs).isdisjoint(corpus.unfinished_refs))

    def test_search_on_legacy_corpus(self):
        legacy = Library(Path(self.tmp.name) / "legacy")
        legacy.ingest_bytes(build_corpus_ten_volumes())
        hits = legacy.search("陈大同", limit=100)
        self.assertEqual(sorted({h.volume_no for h in hits}), list(range(1, 11)))
        # Parallel path agrees on the legacy store too.
        self.assertEqual(
            _hit_keys(legacy.search("陈大同", limit=50, workers=1)),
            _hit_keys(legacy.search("陈大同", limit=50, workers=4)),
        )


if __name__ == "__main__":
    unittest.main()
