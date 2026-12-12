"""End-to-end CLI smoke tests through ``qipu.cli.main``."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from qipu.cli import main


class CliFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.gen_dir = self.root / "gen"
        self.store = self.root / "store"

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, argv):
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = main(argv)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_gen_build_search_game_checkcuts(self):
        rc, out, _ = self.run_cli(["gen", "--out", str(self.gen_dir), "--kind", "pair"])
        self.assertEqual(rc, 0, out)
        pair_file = self.gen_dir / "special_pair.qipu"
        self.assertTrue(pair_file.exists())
        self.assertIn("4425", out)

        rc, out, _ = self.run_cli(["build", "--store", str(self.store), str(pair_file)])
        self.assertEqual(rc, 0, out)
        self.assertIn("volume v1: committed", out)
        self.assertIn("volume v2: committed", out)

        rc, out, _ = self.run_cli(["volumes", "--store", str(self.store), "--verbose"])
        self.assertEqual(rc, 0, out)
        self.assertIn("卷1", out)
        self.assertIn("v0001-g0004", out)
        self.assertIn("v0002-g0001", out)
        self.assertIn("局 4 页22", out)
        self.assertIn("局 1 页31", out)

        rc, out, _ = self.run_cli(["search", "--store", str(self.store), "炮八平七", "--json"])
        self.assertEqual(rc, 0, out)
        hits = json.loads(out)
        move_anchors = {(h["ref"], h["move_no"]) for h in hits if h["kind"] == "move"}
        self.assertIn(("v0001-g0004", 5), move_anchors)
        self.assertIn(("v0002-g0001", 5), move_anchors)

        rc, out, _ = self.run_cli(["search", "--store", str(self.store), "周鹤鸣"])
        self.assertEqual(rc, 0, out)
        self.assertIn("v0002-g0001", out)

        rc, out, _ = self.run_cli(["game", "--store", str(self.store), "v0001-g0004",
                                "--move", "7", "--json"])
        self.assertEqual(rc, 0, out)
        target = json.loads(out)
        self.assertEqual(target["move_text"], "车一进一")
        self.assertEqual(target["paper_page"], 22)

        rc, out, _ = self.run_cli(["check-cuts", str(pair_file)])
        self.assertEqual(rc, 0, out)
        self.assertIn("ok=True", out)

    def test_cli_error_returns_1(self):
        rc, out, err = self.run_cli(["game", "--store", str(self.store), "v0009-g0009"])
        self.assertEqual(rc, 1)
        self.assertIn("error:", err)


if __name__ == "__main__":
    unittest.main()
