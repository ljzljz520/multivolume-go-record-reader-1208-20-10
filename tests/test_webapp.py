"""HTTP API + SPA smoke tests for the web reader."""

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from qipu.fixtures import build_guide_corpus, build_special_pair
from qipu.store import Library
from qipu.webapp import build_server


class WebReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.store = Path(cls.tmp.name) / "store"
        Library(cls.store).ingest_bytes(build_special_pair().combined)
        cls.server = build_server(cls.store, host="127.0.0.1", port=0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True
        )
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.tmp.cleanup()

    def _url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def get_json(self, path):
        with urllib.request.urlopen(self._url(path), timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def get_text(self, path):
        with urllib.request.urlopen(self._url(path), timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8")

    def post_json(self, path, payload):
        req = urllib.request.Request(
            self._url(path),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_index_served(self):
        status, html = self.get_text("/")
        self.assertEqual(status, 200)
        self.assertIn("分卷棋谱阅读器", html)
        self.assertIn("/api/search", html)
        self.assertIn("boardSVG", html)

    def test_health_and_volumes(self):
        _, health = self.get_json("/api/health")
        self.assertTrue(health["ok"])
        self.assertEqual(health["volumes"], 2)
        _, data = self.get_json("/api/volumes")
        self.assertEqual([v["volume_no"] for v in data["volumes"]], [1, 2])

    def test_volume_tree_is_light(self):
        _, idx = self.get_json("/api/volume/2")
        self.assertEqual(idx["game_count"], 2)
        self.assertEqual([g["game_no"] for g in idx["games"]], [1, 2])
        self.assertNotIn("moves", idx["games"][0])
        self.assertEqual(idx["games"][0]["paper_page"], 31)

    def test_game_click_landing_and_search(self):
        _, data = self.get_json("/api/game/v0001-g0004?move=7")
        self.assertEqual(data["click"]["move_text"], "车一进一")
        self.assertEqual((data["click"]["volume_no"], data["click"]["paper_page"],
                         data["click"]["game_no"], data["click"]["move_no"]), (1, 22, 4, 7))
        self.assertEqual(data["game"]["move_count"], 11)

        _, search = self.get_json("/api/search?q=" + urllib.parse.quote("炮八平七"))
        anchors = {(h["ref"], h["move_no"]) for h in search["hits"] if h["kind"] == "move"}
        self.assertIn(("v0001-g0004", 5), anchors)
        self.assertIn(("v0002-g0001", 5), anchors)

        _, names = self.get_json("/api/search?q=" + urllib.parse.quote("周鹤鸣"))
        self.assertTrue(any(h["ref"] == "v0002-g0001" for h in names["hits"]))

    def test_bad_ref_and_unknown_route(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get_json("/api/game/g1")
        self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get_json("/api/nope")
        self.assertEqual(cm.exception.code, 404)

    def test_pin_create_resolve_and_compare(self):
        status, body = self.post_json("/api/pins", {
            "source_key": "v0001-g0004", "target_ref": "v0002-g0001", "target_move": 5,
            "note": "web test",
        })
        self.assertEqual(status, 201, body)
        pin_id = body["pin"]["pin_id"]
        _, resolved = self.get_json(f"/api/pin/{pin_id}")
        self.assertEqual(resolved["target"]["paper_page"], 31)
        self.assertEqual(resolved["source"]["kind"], "committed")

        _, cmp = self.get_json("/api/compare?a=v0001-g0004&b=v0002-g0001")
        self.assertEqual(cmp["common_opening_moves"], 6)
        self.assertFalse(cmp["pairs"][6]["same"])

        status, bad = self.post_json("/api/pins", {
            "source_key": "draft:x:v0001:g0004", "target_ref": "v9999-g0001",
        })
        self.assertEqual(status, 404, bad)

    def test_demo_pair_quarantine_then_resume(self):
        demo_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(demo_tmp.cleanup)
        demo_store = Path(demo_tmp.name) / "demo-store"
        demo_server = build_server(demo_store, host="127.0.0.1", port=0)
        demo_port = demo_server.server_address[1]
        demo_thread = threading.Thread(
            target=demo_server.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True
        )
        demo_thread.start()
        self.addCleanup(demo_server.shutdown)
        self.addCleanup(demo_server.server_close)
        self.addCleanup(demo_thread.join, 5)
        base = f"http://127.0.0.1:{demo_port}"

        def get(path):
            with urllib.request.urlopen(base + path, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        def post(path, payload=None):
            req = urllib.request.Request(
                base + path, data=json.dumps(payload or {}).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        status, started = post("/api/demo/pair/start")
        self.assertEqual(status, 201, started)
        snap = started["preview"]["snapshot"]
        self.assertEqual(snap["open_volume_nos"], [1])
        self.assertEqual(len(started["preview"]["route_hints"]), 2)

        # Nothing committed yet: the secondary-route game number is invisible.
        _, search = get("/api/search?q=" + urllib.parse.quote("周鹤鸣"))
        self.assertEqual(search["hits"], [])
        with self.assertRaises(urllib.error.HTTPError) as cm:
            get("/api/game/v0002-g0001")
        self.assertEqual(cm.exception.code, 404)
        status, rejected = post("/api/pins", {
            "source_key": "draft:web-pair-live:v0001:g0004", "target_ref": "v0002-g0001",
        })
        self.assertEqual(status, 404, rejected)

        status, resumed = post("/api/demo/pair/resume")
        self.assertEqual(status, 200, resumed)
        self.assertEqual([c["volume_no"] for c in resumed["commits"] if c["created"]], [1, 2])
        _, target = get("/api/game/v0002-g0001?move=7")
        self.assertEqual(target["click"]["move_text"], "兵七进一")

        # The draft session is listed and still carries its quarantine hints.
        _, drafts = get("/api/drafts")
        self.assertIn("web-pair-live", [d["session_id"] for d in drafts["drafts"]])
        _, draft = get("/api/draft/web-pair-live")
        self.assertEqual({h["kind"] for h in draft["route_hints"]},
                         {"volume_header", "game_number"})


class GuideWebFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.store = Path(cls.tmp.name) / "store"
        Library(cls.store).ingest_bytes(build_guide_corpus().stream)
        cls.server = build_server(cls.store, host="127.0.0.1", port=0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True
        )
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.tmp.cleanup()

    def _url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def get_json(self, path):
        with urllib.request.urlopen(self._url(path), timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def post_json(self, path, payload):
        req = urllib.request.Request(
            self._url(path),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_recommend_review_approve_catalog(self):
        status, body = self.post_json("/api/guide/recommend", {
            "name": "web-coach", "opening_keywords": ["中炮"], "difficulty": "中级", "limit": 30,
        })
        self.assertEqual(status, 201, body)
        self.assertTrue(body["created"])
        pick = body["created"][0]
        self.assertNotIn(pick["ref"], build_guide_corpus().unfinished_refs)
        pick_id = pick["pick_id"]

        # Detail endpoint resolves every key-move click to paper coordinates.
        _, detail = self.get_json(f"/api/guide/pick/{pick_id}")
        self.assertEqual(len(detail["key_move_clicks"]), len(pick["key_moves"]))
        self.assertTrue(all(c["paper_page"] is not None for c in detail["key_move_clicks"]))

        # Approval before reviewing all key moves is rejected.
        status, err = self.post_json(f"/api/guide/pick/{pick_id}/approve", {})
        self.assertEqual(status, 400, err)

        for n in pick["key_moves"]:
            status, reviewed = self.post_json(f"/api/guide/pick/{pick_id}/review", {"move_no": n})
            self.assertEqual(status, 200, reviewed)
        self.assertEqual(reviewed["pick"]["status"], "reviewed")

        status, approved = self.post_json(f"/api/guide/pick/{pick_id}/approve", {})
        self.assertEqual(status, 200, approved)
        self.assertEqual(approved["pick"]["status"], "approved")
        _, catalog = self.get_json("/api/guide/catalog")
        self.assertIn(pick["ref"], {e["ref"] for e in catalog["entries"]})

        # Listing honors the status filter.
        _, listed = self.get_json("/api/guide/picks?status=approved")
        self.assertIn(pick_id, {p["pick_id"] for p in listed["picks"]})

    def test_reprints_and_unfiltered_recommend(self):
        status, body = self.post_json("/api/guide/recommend", {"limit": 200})
        self.assertEqual(status, 201, body)
        corpus = build_guide_corpus()
        refs = {p["ref"] for p in body["picks"]}
        # 54 unique closed bodies; no unfinished game and no reprint ref selected.
        self.assertEqual(len(refs), 54)
        self.assertTrue(set(refs).isdisjoint(corpus.unfinished_refs))
        self.assertTrue(set(refs).isdisjoint(corpus.reprint_refs))
        groups = [p for p in body["picks"] if p["reprint_refs"]]
        self.assertEqual(len(groups), 4)

    def test_bad_pick_id_is_400(self):
        status, err = self.post_json("/api/guide/pick/nope/review", {"move_no": 1})
        self.assertEqual(status, 400, err)


if __name__ == "__main__":
    unittest.main()
