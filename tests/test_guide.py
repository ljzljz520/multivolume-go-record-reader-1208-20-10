"""名局导读助手：荐局口径、关键手复核、批准入册与转载/未完局规则。"""

import tempfile
import unittest
from pathlib import Path

from qipu.errors import DraftIsolationError
from qipu.fixtures import (
    OPENING_PINGFENG,
    OPENING_XIANREN,
    OPENING_ZHONGPAO,
    build_guide_corpus,
)
from qipu.guide import (
    GuideError,
    GuideStore,
    body_fingerprint,
    classify_difficulty,
    guide_cut_positions,
    key_moves_for,
    run_guide_catalog,
)
from qipu.model import (
    DIFFICULTY_BANDS,
    CoachProfile,
    PICK_APPROVED,
    PICK_RECOMMENDED,
    PICK_REJECTED,
    PICK_REVIEWED,
)
from qipu.parser import parse_all
from qipu.store import Library


class GuideFixtureShapeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.corpus = build_guide_corpus()
        cls.parsed = parse_all(cls.corpus.stream)

    def test_sixty_headers_with_two_unfinished(self):
        self.assertEqual(self.corpus.total_game_headers, 60)
        self.assertEqual(sum(len(v.games) for v in self.parsed.volumes), 60)
        self.assertEqual(len(self.parsed.closed_order), 58)
        unclosed = sorted(g.ref for v in self.parsed.volumes for g in v.games if not g.closed)
        self.assertEqual(unclosed, self.corpus.unfinished_refs)
        self.assertEqual(unclosed, ["v0006-g0009", "v0006-g0010"])
        self.assertTrue(all(v.sealed for v in self.parsed.volumes))

    def test_reprints_share_body_fingerprint(self):
        games = {(g.volume_no, g.g): g for v in self.parsed.volumes for g in v.games}
        for src, reprint in zip(self.corpus.expected["reprint_sources"], self.corpus.reprint_refs):
            sv, sg = int(src[1:5]), int(src[7:11])
            rv, rg = int(reprint[1:5]), int(reprint[7:11])
            self.assertEqual(
                body_fingerprint(games[(sv, sg)]),
                body_fingerprint(games[(rv, rg)]),
            )
        # Paper coordinate differences must not collapse distinct games.
        unique = {
            body_fingerprint(g)
            for v in self.parsed.volumes for g in v.games if g.closed
        }
        self.assertEqual(len(unique), 54)  # 58 closed - 4 reprints

    def test_difficulty_and_key_moves(self):
        self.assertEqual(classify_difficulty(10), "入门")
        self.assertEqual(classify_difficulty(18), "中级")
        self.assertEqual(classify_difficulty(28), "高级")
        self.assertEqual(classify_difficulty(40), "名局")
        game = self.parsed.volumes[0].games[0]
        self.assertEqual(key_moves_for(game), [1, (game.move_count + 1) // 2, game.move_count])

    def test_coach_profile_bands(self):
        for name, (lo, hi) in DIFFICULTY_BANDS.items():
            p = CoachProfile(difficulty=name)
            self.assertEqual((p.min_moves, p.max_moves), (lo, hi))
        with self.assertRaises(ValueError):
            CoachProfile(difficulty="不存在的档")
        # Explicit bounds are respected alongside the band.
        p = CoachProfile.from_dict({"difficulty": "中级", "min_moves": 15})
        self.assertEqual((p.min_moves, p.max_moves), (15, 22))


class GuideWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lib = Library(Path(self.tmp.name) / "lib")
        self.lib.ingest_bytes(build_guide_corpus().stream)
        self.guide = GuideStore(self.lib)

    def tearDown(self):
        self.tmp.cleanup()

    def test_unfinished_games_are_never_recommended(self):
        picks = self.guide.recommend(CoachProfile(limit=200))
        refs = {p.ref for p in picks}
        self.assertEqual(len(picks), 54)  # unique closed bodies only
        for ref in build_guide_corpus().unfinished_refs:
            self.assertNotIn(ref, refs)

    def test_reprints_are_recorded_but_never_selected(self):
        corpus = build_guide_corpus()
        self.guide.recommend(CoachProfile(limit=200))
        picked = {p.ref for p in self.guide.list_picks()}
        for ref in corpus.reprint_refs:
            self.assertNotIn(ref, picked)
        groups = {p.ref: p.reprint_refs for p in self.guide.list_picks() if p.reprint_refs}
        self.assertEqual(len(groups), 4)
        for owner, extras in groups.items():
            self.assertTrue(all(r not in picked for r in extras))
            # The reprint link points at a real committed game.
            for r in extras:
                self.assertTrue(self.lib.ref_exists(r))

    def test_difficulty_and_opening_filters(self):
        for difficulty, (lo, hi) in DIFFICULTY_BANDS.items():
            store = GuideStore(Library(Path(self.tmp.name) / f"d-{difficulty}"))
            store.library.ingest_bytes(build_guide_corpus().stream)
            picks = store.recommend(CoachProfile(difficulty=difficulty, limit=200))
            self.assertTrue(picks)
            self.assertTrue(all(lo <= p.move_count <= hi for p in picks))
        store = GuideStore(Library(Path(self.tmp.name) / "op"))
        store.library.ingest_bytes(build_guide_corpus().stream)
        picks = store.recommend(CoachProfile(opening_keywords=[OPENING_ZHONGPAO], limit=200))
        self.assertTrue(picks)
        # Opening keyword must appear in the committed search text.
        refs = [p.ref for p in picks]
        rows = [self.lib.game_summary(r) for r in refs]
        self.assertTrue(all(OPENING_ZHONGPAO in r["search_text"] for r in rows))

    def test_key_move_review_then_approve_guard(self):
        picks = self.guide.recommend(
            CoachProfile(opening_keywords=[OPENING_PINGFENG], difficulty="入门", limit=5)
        )
        pick = picks[0]
        self.assertEqual(pick.status, PICK_RECOMMENDED)
        # Cannot approve before every key move is reviewed.
        with self.assertRaises(DraftIsolationError):
            self.guide.approve(pick.pick_id)
        # A non-key move cannot be marked reviewed.
        with self.assertRaises(GuideError):
            self.guide.record_click_review(pick.pick_id, 9999)
        for n in pick.key_moves:
            updated = self.guide.record_click_review(pick.pick_id, n)
            # Review resolves through the real paper-coordinate click path.
            click = self.lib.resolve_click(pick.ref, n)
            self.assertEqual(click.move_no, n)
        self.assertEqual(updated.status, PICK_REVIEWED)
        self.assertEqual(set(updated.reviewed_moves), set(pick.key_moves))
        approved = self.guide.approve(pick.pick_id)
        self.assertEqual(approved.status, PICK_APPROVED)
        catalog = self.guide.catalog()
        self.assertIn(pick.ref, {e["ref"] for e in catalog["entries"]})
        # Catalog entry carries clickable key-move paper anchors.
        entry = next(e for e in catalog["entries"] if e["ref"] == pick.ref)
        self.assertEqual([c["move_no"] for c in entry["key_move_clicks"]], pick.key_moves)

    def test_reject_and_reopen(self):
        pick = self.guide.recommend(CoachProfile(difficulty="名局", limit=1))[0]
        rejected = self.guide.reject(pick.pick_id, note="不采用")
        self.assertEqual(rejected.status, PICK_REJECTED)
        self.assertNotIn(pick.ref, {e["ref"] for e in self.guide.catalog()["entries"]})
        reset = self.guide.reset_to_recommended(pick.pick_id)
        self.assertEqual(reset.status, PICK_RECOMMENDED)
        self.assertEqual(reset.reviewed_moves, [])

    def test_recommend_is_idempotent(self):
        profile = CoachProfile(limit=200)
        first = self.guide.recommend(profile)
        second = self.guide.recommend(profile)
        self.assertEqual(len(first), 54)
        self.assertEqual(second, [])
        self.assertEqual(len(self.guide.list_picks()), 54)


class CutTraversalInvariantTests(unittest.TestCase):
    def test_catalog_branch_matches_whole_stream_at_every_cut(self):
        corpus = build_guide_corpus()
        positions = guide_cut_positions(corpus.stream)
        # Cuts cover both game-number (重号) fields and ENDGAME (终局) markers.
        self.assertGreater(len(positions), 500)
        with tempfile.TemporaryDirectory() as td:
            lib = Library(Path(td) / "lib")
            profile = CoachProfile(name="cut", opening_keywords=[OPENING_XIANREN],
                                   difficulty="高级", limit=30)
            run = run_guide_catalog(lib, corpus.stream, profile, cuts=positions)
            self.assertTrue(run.invariant_ok, run.failures[:3])
            self.assertEqual(run.cuts_tested, len(positions))
            # Every cut reproduces the whole-stream closed-game branch exactly.
            self.assertTrue(all(branch == run.whole_branch for branch in run.cut_branches))
            whole_volumes = sorted(v.v for v in parse_all(corpus.stream).volumes if v.sealed)
            # The branch path itself spans every sealed volume, including volumes
            # the narrow coach profile happens not to pick from.
            branch_refs = set(run.whole_branch)
            self.assertEqual(sorted({int(r[1:5]) for r in branch_refs}), whole_volumes)
            self.assertEqual(len(run.whole_branch), 58)
            # Catalog obeys the same publish rules.
            refs = {e["ref"] for e in run.catalog["entries"]}
            self.assertTrue(set(refs).isdisjoint(corpus.unfinished_refs))
            self.assertTrue(set(refs).isdisjoint(corpus.reprint_refs))

            # A full-scope catalog enrolls picks across all six sealed volumes.
            full_lib = Library(Path(td) / "full")
            full_run = run_guide_catalog(full_lib, corpus.stream, CoachProfile(limit=200))
            self.assertTrue(full_run.invariant_ok)
            self.assertEqual(sorted(full_run.catalog["volume_nos"]), whole_volumes)
            full_refs = {e["ref"] for e in full_run.catalog["entries"]}
            self.assertEqual(len(full_refs), 54)  # unique closed bodies
            self.assertTrue(set(full_refs).isdisjoint(corpus.unfinished_refs))
            self.assertTrue(set(full_refs).isdisjoint(corpus.reprint_refs))

    def test_search_excludes_unfinished_games(self):
        corpus = build_guide_corpus()
        with tempfile.TemporaryDirectory() as td:
            lib = Library(Path(td) / "lib")
            lib.ingest_bytes(corpus.stream)
            hits = lib.search("名局导读样谱", limit=200)
            refs = {h.ref for h in hits}
            self.assertEqual(len(refs), 58)  # closed games only
            self.assertTrue(set(refs).isdisjoint(corpus.unfinished_refs))


if __name__ == "__main__":
    unittest.main()
