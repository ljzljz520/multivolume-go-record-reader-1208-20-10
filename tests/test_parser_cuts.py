"""Byte-chunk invariance: every split position on an adversarial stream."""

import unittest

from qipu.grammar import (
    FRAME_INTRO,
    build_boundary_frame,
    build_comment,
    build_endgame,
    build_game_header,
    build_move,
    build_stream_magic,
    build_volume_header,
    sha256_hex,
)
from qipu.parser import (
    IncrementalParser,
    canonical_signature,
    check_chunk_cuts,
    parse_all,
)
from qipu.errors import DigestMismatch, FormatError


def build_adversarial_stream() -> bytes:
    """Small stream containing every cut-sensitive token."""
    vol1 = build_volume_header(1, page0=1, page1=12, title="切分测试卷一")
    vol1 += build_game_header(1, page=1, red="甲", black="乙", result="红胜")
    vol1 += build_move(1, "炮二平五", "7,2->4,2")
    vol1 += build_move(2, "马8进7")
    # Commentary with raw separator wording, an escaped newline and an escaped frame.
    vol1 += build_comment(
        "评语含 @QV/VOL 与 QVB 字样；换行转义\n第二行；引用 \x1bQVB\tv=1\x1b\\ 帧。"
    )
    vol1 += build_endgame()
    f1 = build_boundary_frame(volume_no=1, next_volume=2, seq=1,
                              digest=sha256_hex(vol1), length=len(vol1))
    vol2 = build_volume_header(2, page0=13, page1=24, title="切分测试卷二")
    vol2 += build_game_header(1, page=13, red="丙", black="丁")
    vol2 += build_move(1, "炮二平五")
    vol2 += build_comment("第二卷评语，含反斜杠 \\\\ 与制表\t。")
    vol2 += build_endgame()
    f2 = build_boundary_frame(volume_no=2, next_volume=3, seq=2,
                              digest=sha256_hex(vol2), length=len(vol2))
    return build_stream_magic() + vol1 + f1 + vol2 + f2


class CutInvarianceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = build_adversarial_stream()
        cls.reference = parse_all(cls.data)
        cls.ref_sig = canonical_signature(cls.reference)

    def test_whole_parse_structure(self):
        self.assertEqual([v.v for v in self.reference.volumes], [1, 2])
        self.assertTrue(all(v.sealed for v in self.reference.volumes))
        self.assertEqual([ref for _, _, ref in self.reference.closed_order],
                         ["v0001-g0001", "v0002-g0001"])
        g1 = self.reference.volumes[0].games[0]
        self.assertEqual(g1.move_count, 2)
        self.assertIn("@QV/VOL", g1.comments[0])
        self.assertIn("\n", g1.comments[0])  # decoded escape restored

    def test_every_two_chunk_split(self):
        report = check_chunk_cuts(self.data, every_two_chunk=True, token_cuts=False)
        self.assertTrue(report.ok, msg=str(report.failures[:3]))
        self.assertEqual(report.tested, len(self.data) + 1)

    def test_byte_by_byte_feeding(self):
        parser = IncrementalParser()
        for b in self.data:
            parser.feed(bytes([b]))
        parser.finish()
        self.assertEqual(canonical_signature(parser), self.ref_sig)

    def test_every_byte_inside_sensitive_tokens(self):
        report = check_chunk_cuts(self.data, every_two_chunk=False, token_cuts=True)
        self.assertTrue(report.ok, msg=str(report.failures[:3]))
        self.assertGreater(report.tested, 20)

    def test_chunk_size_matrix(self):
        for size in (1, 2, 3, 4, 5, 7, 11, 32, 128):
            parser = IncrementalParser()
            for i in range(0, len(self.data), size):
                parser.feed(self.data[i:i + size])
            parser.finish()
            self.assertEqual(canonical_signature(parser), self.ref_sig, size)

    def test_pause_before_boundary_is_preview_only(self):
        cut = self.data.index(FRAME_INTRO)
        parser = IncrementalParser()
        parser.feed(self.data[:cut])
        snap = parser.preview()
        self.assertEqual(snap.open_volume_nos, [1])
        self.assertEqual([c["ref"] for c in snap.closed_games], ["v0001-g0001"])
        self.assertIsNone(parser._volume_by_no(2))
        # Resuming with the rest reconstructs everything.
        parser.feed(self.data[cut:])
        parser.finish()
        self.assertEqual(canonical_signature(parser), self.ref_sig)

    def test_half_volume_header_is_preview(self):
        tag = b"@QV/VOL\t"
        start = self.data.index(tag, self.data.index(FRAME_INTRO) + 1)
        half = start + len(b"@QV/VOL\tv=2\tpage0=13")
        parser = IncrementalParser()
        parser.feed(self.data[:half])
        snap = parser.preview()
        self.assertIsNotNone(snap.partial_volume_header)
        self.assertEqual(snap.partial_volume_header["volume_no"], 2)
        self.assertTrue(all(v.v != 2 for v in parser.volumes))

    def test_cut_inside_game_number(self):
        # Cut immediately after 'g=' of the second volume's game header.
        first_frame = self.data.index(FRAME_INTRO)
        second_game = self.data.index(b"@QV/GAME", first_frame)
        eq = self.data.index(b"g=", second_game)
        parser = IncrementalParser()
        parser.feed(self.data[:eq + 2])  # prefix ends right after 'g='
        snap = parser.preview()
        self.assertIn("g=", snap.pending_line)
        self.assertTrue(all(v.v != 2 or not v.games for v in parser.volumes))
        parser.feed(self.data[eq + 2:])
        parser.finish()
        self.assertEqual(canonical_signature(parser), self.ref_sig)

    def test_bad_digest_is_rejected(self):
        bad = bytearray(self.data)
        # Alter an ASCII move-number digit inside the first sealed segment so
        # the boundary digest no longer matches the segment bytes.
        npos = bad.index(b"n=1\t") + 2
        self.assertEqual(bad[npos:npos + 1], b"1")
        bad[npos] = ord("2")
        parser = IncrementalParser()
        with self.assertRaises(DigestMismatch):
            parser.feed(bytes(bad))

    def test_unknown_qv_tag_raises(self):
        with self.assertRaises(FormatError):
            parse_all(b"@QV/BOGUS\tx=1\n")


if __name__ == "__main__":
    unittest.main()
