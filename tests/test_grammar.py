"""Tests for the qipu grammar / escaping / frame layer."""

import unittest

from qipu.grammar import (
    FRAME_INTRO,
    FRAME_TERM,
    build_boundary_frame,
    build_comment,
    build_move,
    build_volume_header,
    decode_escape,
    encode_escape,
    parse_kv_line,
    sha256_hex,
)
from qipu.model import parse_ref, ref_for


class EscapeTests(unittest.TestCase):
    def test_round_trip_special_characters(self):
        text = "炮二平五\n第二行\t制表\\反斜杠\x1bQVB帧尾\r回车"
        encoded = encode_escape(text)
        self.assertNotIn("\n", encoded)
        self.assertNotIn("\t", encoded)
        self.assertNotIn("\x1b", encoded)
        self.assertEqual(decode_escape(encoded), text)

    def test_comment_with_separator_wording_survives(self):
        comment = build_comment("正文里有 @QV/VOL、@QV/GAME 和 QVB 字样，还有 \x1bQVB\tv=1\x1b\\")
        # Physical record is one line and keeps the escaped frame as text.
        self.assertFalse(comment.startswith(FRAME_INTRO))
        self.assertIn(b"@QV/VOL", comment)
        self.assertIn(b"\\eQVB", comment)

    def test_trailing_backslash_is_retained_for_chunk_reassembly(self):
        self.assertEqual(decode_escape("abc\\"), "abc\\")
        self.assertEqual(decode_escape("\\n"), "\n")


class FrameTests(unittest.TestCase):
    def test_boundary_frame_round_trip_fields(self):
        segment = b"@QV/VOL\tv=7\n"
        frame = build_boundary_frame(volume_no=7, next_volume=8, seq=3,
                                     digest=sha256_hex(segment), length=len(segment))
        self.assertTrue(frame.startswith(FRAME_INTRO))
        self.assertTrue(frame.endswith(FRAME_TERM))
        payload = frame[len(FRAME_INTRO):-len(FRAME_TERM)]
        fields = dict(part.split(b"=", 1) for part in payload.split(b"\t"))
        self.assertEqual(fields[b"v"], b"7")
        self.assertEqual(fields[b"to"], b"8")
        self.assertEqual(fields[b"seq"], b"3")
        self.assertEqual(fields[b"digest"], sha256_hex(segment).encode())
        self.assertEqual(int(fields[b"bytes"]), len(segment))

    def test_kv_line_parser(self):
        line = build_volume_header(3, page0=10, page1=20, title="卷三")
        fields = parse_kv_line(line, b"@QV/VOL")
        self.assertEqual(fields["v"], "3")
        self.assertEqual(fields["page0"], "10")
        self.assertEqual(fields["title"], "卷三")

    def test_ref_helpers(self):
        self.assertEqual(ref_for(1, 1), "v0001-g0001")
        self.assertEqual(ref_for(10, 42), "v0010-g0042")
        self.assertEqual(parse_ref("v0002-g0001"), (2, 1))
        for bad in ("g1", "v1-g1", "v0001-g00", "x0001-g0001"):
            with self.assertRaises(ValueError):
                parse_ref(bad)

    def test_move_builder_shape(self):
        line = build_move(1, "炮二平五", "7,2->4,2")
        self.assertTrue(line.startswith(b"@QV/MOVE\tn=1\ttext="))
        self.assertIn(b"coord=7,2->4,2", line)


if __name__ == "__main__":
    unittest.main()
