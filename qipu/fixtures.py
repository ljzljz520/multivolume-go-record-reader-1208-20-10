"""Deterministic fixture/corpus generators.

These produce the exact record groups called out by the acceptance brief:

* ten volumes in which the same opponent names recur in every volume;
* a special adjacent pair whose first six moves are byte-identical, with the
  first volume's last game ending immediately before the volume-boundary
  escape and the second volume's game number arriving on a secondary route;
* a ~50 MiB corpus for the throughput / P95 benchmarks.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from pathlib import Path

from .grammar import (
    build_boundary_frame,
    build_comment,
    build_endgame,
    build_game_header,
    build_move,
    build_stream_magic,
    build_volume_header,
    sha256_hex,
)

SAME_RED = "陈大同"
SAME_BLACK = "林静"

# A realistic shared 中炮 opening; coords use x=0..8 (Red's left -> right as
# seen from the Red side), y=0..9 (Red baseline -> Black baseline).
SHARED_OPENING: list[tuple[str, str | None]] = [
    ("炮二平五", "7,2->4,2"),
    ("马8进7", "7,7->6,5"),
    ("马二进三", "7,0->6,2"),
    ("车9平8", "8,9->7,9"),
    ("炮八平七", "1,2->2,2"),
    ("马2进3", "1,7->2,5"),
]

VOL1_LAST_DIVERGENCE = ("车一进一", "8,0->8,1")
VOL2_FIRST_DIVERGENCE = ("兵七进一", "2,3->2,4")

TRAP_COMMENT = (
    "棋评正文里即使原样写着分隔字样 @QV/VOL、@QV/GAME、QVB 或 @@QV-BOUNDARY，"
    "也只是评注文字，绝不能因此新开一卷。"
)
ESCAPED_FRAME_COMMENT = (
    "若要在评语中引用卷界转义帧，必须转义："
    "\x1bQVB\tv=99\tto=10\x1b\\ 这一段在解码后应原样回到正文。"
)

MOVE_POOL = [
    "炮二平五", "马8进7", "马二进三", "车9平8", "炮八平七", "马2进3",
    "车一平二", "卒7进1", "兵七进一", "马八进九", "炮8进4", "相三进五",
    "士四进五", "车二进六", "马7进6", "炮五进四", "卒3进1", "兵三进一",
    "车九平八", "炮2进4", "马九进八", "炮七进四", "车八进四", "象3进5",
    "炮五平六", "马3退5", "车二平三", "炮8退1", "兵五进一", "马6进7",
    "炮六平三", "车1平2", "仕六进五", "相七进九", "炮2平5", "车三退二",
    "马5进3", "兵九进一", "卒9进1", "车八平六", "炮5进3",
]

RED_PLAYERS = ["陈大同", "王铁山", "李青松", "赵观澜", "孙明远", "周砚秋"]
BLACK_PLAYERS = ["林静", "吴承宇", "郑百川", "冯守拙", "褚连山", "卫长青"]
RESULTS = ["红胜", "黑胜", "和棋"]


@dataclass
class PairFixture:
    combined: bytes
    vol1_segment: bytes
    vol2_segment: bytes
    boundary1: bytes
    boundary2: bytes
    cut_before_boundary1: int
    shared_opening: list[tuple[str, str | None]] = field(default_factory=lambda: list(SHARED_OPENING))
    secondary_route: list[dict] = field(default_factory=list)
    expected: dict = field(default_factory=dict)


def _game_bytes(
    game_no: int,
    page: int,
    red: str,
    black: str,
    moves: list[tuple[str, str | None]],
    comments: list[str],
    *,
    result: str = "",
    date: str = "",
    event: str = "",
) -> bytes:
    out = build_game_header(game_no, page=page, red=red, black=black, result=result, date=date, event=event)
    for n, (text, coord) in enumerate(moves, start=1):
        out += build_move(n, text, coord)
    for comment in comments:
        out += build_comment(comment)
    out += build_endgame()
    return out


def _finish_volume(header: bytes, body: bytes, *, volume_no: int, next_volume: int, seq: int) -> tuple[bytes, bytes]:
    segment = header + body
    frame = build_boundary_frame(
        volume_no=volume_no,
        next_volume=next_volume,
        seq=seq,
        digest=sha256_hex(segment),
        length=len(segment),
    )
    return segment, frame


def build_special_pair() -> PairFixture:
    """Adjacent volumes with an identical opening and the exact trap layout."""
    h1 = build_volume_header(1, page0=1, page1=28, title="棋谱合编·卷一")
    body1 = b""
    body1 += _game_bytes(1, 2, "王铁山", "郑百川", _random_moves(10, seed=101),
                         ["卷一第一局，中规中矩的仙人指路变例。", TRAP_COMMENT],
                         result="红胜", date="1984-03-02", event="全国赛")
    body1 += _game_bytes(2, 8, "李青松", "冯守拙", _random_moves(12, seed=102),
                         ["第二局残棋，车兵联攻。", ESCAPED_FRAME_COMMENT],
                         result="黑胜", date="1984-03-05", event="全国赛")
    body1 += _game_bytes(3, 14, "赵观澜", "褚连山", _random_moves(8, seed=103),
                         ["第三局四平炮对屏风马。"], result="和棋", date="1984-03-08", event="全国赛")

    last_moves = list(SHARED_OPENING) + [VOL1_LAST_DIVERGENCE] + [
        ("车九进一", None), ("卒1进1", None), ("炮七平九", None), ("马3进2", None),
    ]
    body1 += _game_bytes(
        4, 22, SAME_RED, "吴承宇", last_moves,
        [
            "卷一末局（纸谱第22页）：前六手与卷二第一局完全相同，第七手红方走马一进一横车，"
            "是这一局的独有岔路。",
            "本局评注里同样可以出现 @QV/VOL 字样与 QVB 帧名，均不得触发卷界。",
            ESCAPED_FRAME_COMMENT,
        ],
        result="红胜", date="1984-03-12", event="卷一收官战",
    )
    vol1_segment, boundary1 = _finish_volume(h1, body1, volume_no=1, next_volume=2, seq=1)

    h2 = build_volume_header(2, page0=29, page1=56, title="棋谱合编·卷二")
    first_moves = list(SHARED_OPENING) + [VOL2_FIRST_DIVERGENCE] + [
        ("马2进3", None), ("车九平八", None), ("卒3进1", None), ("炮五进四", None),
    ]
    body2 = _game_bytes(
        1, 31, SAME_RED, "周鹤鸣", first_moves,
        [
            "卷二第一局（纸谱第31页）：开头六手与卷一末局一模一样，第七手红方走兵七进一挺兵，"
            "两路由此分开。",
            TRAP_COMMENT,
        ],
        result="和棋", date="1984-03-15", event="卷二开局战",
    )
    body2 += _game_bytes(2, 44, "孙明远", "卫长青", _random_moves(11, seed=202),
                         ["卷二第二局，顺炮直车对横车。", ESCAPED_FRAME_COMMENT],
                         result="红胜", date="1984-03-18", event="卷二第二轮")
    vol2_segment, boundary2 = _finish_volume(h2, body2, volume_no=2, next_volume=3, seq=2)

    magic = build_stream_magic()
    combined = magic + vol1_segment + boundary1 + vol2_segment + boundary2
    cut_before_boundary1 = len(magic) + len(vol1_segment)

    secondary_route = [
        {"kind": "volume_header", "route": "parallel-metadata", "volume_no": 2,
         "page0": 29, "page1": 56, "title": "棋谱合编·卷二", "arrived_at": "pause-before-boundary1"},
        {"kind": "game_number", "route": "parallel-metadata", "volume_no": 2, "game_no": 1,
         "page": 31, "red": SAME_RED, "black": "周鹤鸣", "arrived_at": "pause-before-boundary1"},
    ]
    expected = {
        "vol1_last": {"volume_no": 1, "title": "棋谱合编·卷一", "page": 22, "game_no": 4, "ref": "v0001-g0004",
                      "move7": VOL1_LAST_DIVERGENCE[0], "shared_moves": 6},
        "vol2_first": {"volume_no": 2, "title": "棋谱合编·卷二", "page": 31, "game_no": 1, "ref": "v0002-g0001",
                       "move7": VOL2_FIRST_DIVERGENCE[0], "shared_moves": 6},
        "shared_move_5": {"text": SHARED_OPENING[4][0], "vol1_move_no": 5, "vol2_move_no": 5},
    }
    return PairFixture(
        combined=combined,
        vol1_segment=vol1_segment,
        vol2_segment=vol2_segment,
        boundary1=boundary1,
        boundary2=boundary2,
        cut_before_boundary1=cut_before_boundary1,
        secondary_route=secondary_route,
        expected=expected,
    )


def build_corpus_ten_volumes() -> bytes:
    """Ten volumes; ``陈大同`` vs ``林静`` recurs as game 1 of every volume."""
    out = build_stream_magic()
    for v in range(1, 11):
        page0 = 1 + (v - 1) * 40
        page1 = v * 40
        header = build_volume_header(v, page0=page0, page1=page1, title=f"棋谱十卷·第{v}卷")
        body = b""
        # The same-name record required by the brief: identical pair in all ten.
        body += _game_bytes(
            1, page0 + 1, SAME_RED, SAME_BLACK,
            _random_moves(14, seed=1000 + v),
            [
                f"第{v}卷开篇：{SAME_RED} 与 {SAME_BLACK} 的同名对手记录，纸谱第{page0 + 1}页。",
                TRAP_COMMENT,
                ESCAPED_FRAME_COMMENT,
            ],
            result=RESULTS[v % 3], date=f"199{ (v % 9) + 0 }-0{(v % 9) + 1}-11", event="十卷汇编",
        )
        rng = random.Random(2000 + v)
        game_count = 5
        for g in range(2, game_count + 1):
            red = RED_PLAYERS[(v + g) % len(RED_PLAYERS)]
            black = BLACK_PLAYERS[(v * 2 + g) % len(BLACK_PLAYERS)]
            page = page0 + 2 + g * 6
            moves = _random_moves(10 + rng.randint(0, 8), seed=3000 + v * 31 + g)
            comments = [
                f"第{v}卷第{g}局评注，包含局号字段 g={g} 与卷界字样 QVB/@QV/VOL 的正文引用。",
                TRAP_COMMENT if g % 2 == 0 else "双方争夺战，中局着法紧凑。",
            ]
            if g == game_count:
                comments.append(ESCAPED_FRAME_COMMENT)
            body += _game_bytes(g, page, red, black, moves, comments,
                                result=RESULTS[(v + g) % 3], event="十卷汇编")
        segment, frame = _finish_volume(header, body, volume_no=v, next_volume=v + 1, seq=v)
        out += segment + frame
    return out


def generate_bench_file(path: str | Path, size_mb: float = 50.0, *, volumes: int = 10) -> dict:
    """Generate a deterministic ~``size_mb`` MiB stream and write it to ``path``."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    target = int(size_mb * 1024 * 1024)
    rng = random.Random(9090)
    written = 0
    game_total = 0
    move_total = 0
    with path.open("wb") as fh:
        fh.write(build_stream_magic())
        written += len(build_stream_magic())
        for v in range(1, volumes + 1):
            header = build_volume_header(v, page0=1 + (v - 1) * 200, page1=v * 200,
                                         title=f"性能语料·第{v}卷")
            segment = bytearray(header)
            g = 1
            while len(segment) < target / volumes:
                n_moves = 24 + rng.randint(0, 16)
                moves = [(MOVE_POOL[rng.randrange(len(MOVE_POOL))], None) for _ in range(n_moves)]
                red = RED_PLAYERS[rng.randrange(len(RED_PLAYERS))]
                black = BLACK_PLAYERS[rng.randrange(len(BLACK_PLAYERS))]
                page = 1 + (v - 1) * 200 + (g % 190)
                comment = (
                    f"第{v}卷第{g}局棋评：本语料用于吞吐与随机打开性能验收。"
                    f"正文含分隔字样 @QV/VOL 与 QVB 引用，以及转义片段 "
                    f"\\eQVB\\e\\\\ 和换行转义\\n，均不得误切。种子={(v * 100000 + g)}。"
                )
                gb = _game_bytes(g, page, red, black, moves, [comment],
                                 result=RESULTS[g % 3], event="性能语料")
                segment += gb
                game_total += 1
                move_total += n_moves
                g += 1
            frame = build_boundary_frame(
                volume_no=v, next_volume=v + 1, seq=v,
                digest=sha256_hex(bytes(segment)), length=len(segment),
            )
            fh.write(bytes(segment) + frame)
            written += len(segment) + len(frame)
    return {"path": str(path), "bytes": written, "games": game_total, "moves": move_total, "volumes": volumes}


def _random_moves(count: int, *, seed: int) -> list[tuple[str, str | None]]:
    rng = random.Random(seed)
    moves: list[tuple[str, str | None]] = []
    for i in range(count):
        text = MOVE_POOL[(seed + i * 7 + rng.randrange(5)) % len(MOVE_POOL)]
        moves.append((text, None))
    return moves


# ------------------------------------------------------------- guide corpus
# Distinct opening lines the coach can filter on; each starts with a
# recognizable 布局 name embedded in the move texts.
OPENING_ZHONGPAO = "中炮"
OPENING_PINGFENG = "屏风马"
OPENING_XIANREN = "仙人指路"

GUIDE_OPENINGS: dict[str, list[str]] = {
    OPENING_ZHONGPAO: ["炮二平五", "马8进7", "车一平二", "车9平8", "炮八平七"],
    OPENING_PINGFENG: ["马二进三", "马8进7", "兵三进一", "马2进3", "车一平二"],
    OPENING_XIANREN: ["兵七进一", "炮2平3", "马八进九", "马2进1", "车九平八"],
}

# Difficulty bands drive the move counts so every 难度 is represented.
GUIDE_BAND_COUNTS = {"入门": 10, "中级": 18, "高级": 28, "名局": 40}

GUIDE_RED_PLAYERS = ["陈大同", "王铁山", "李青松", "赵观澜", "孙明远", "周砚秋", "钱观澜"]
GUIDE_BLACK_PLAYERS = ["林静", "吴承宇", "郑百川", "冯守拙", "褚连山", "卫长青", "蒋远山"]


@dataclass
class GuideCorpus:
    stream: bytes
    volume_count: int
    total_game_headers: int          # GAME records written (includes unfinished)
    closed_game_count: int           # games that carry ENDGAME
    unfinished_refs: list[str]       # paper coords without ENDGAME
    reprint_refs: list[str]          # later printings of an earlier game body
    canonical_refs: list[str]        # unique body fingerprints, first printing
    opening_refs: dict[str, list[str]]
    expected: dict


def _guide_moves(opening: str, total: int, *, seed: int) -> list[tuple[str, str | None]]:
    rng = random.Random(seed)
    head = [(text, None) for text in GUIDE_OPENINGS[opening]]
    # Keep the finished game inside the requested move-count band even when the
    # opening line itself is long (e.g. five named opening moves).
    if len(head) >= total:
        return head[:total]
    tail = [(MOVE_POOL[rng.randrange(len(MOVE_POOL))], None) for _ in range(total - len(head))]
    return head + tail


def _guide_game(
    game_no: int, page: int, red: str, black: str, opening: str, total_moves: int,
    *, seed: int, result: str = "红胜", event: str = "名局导读样谱", closed: bool = True,
) -> bytes:
    moves = _guide_moves(opening, total_moves, seed=seed)
    out = build_game_header(game_no, page=page, red=red, black=black,
                            result=result if closed else "", date="1990-05-04", event=event)
    for n, (text, coord) in enumerate(moves, start=1):
        out += build_move(n, text, coord)
    out += build_comment(f"{opening}布局导读样局，第{game_no}局。")
    if closed:
        out += build_endgame()
    return out


def build_guide_corpus() -> GuideCorpus:
    """Six volumes / ten GAME headers each = 60 records.

    Layout:
      * volumes 1-5 hold ten *closed* games each (50 finished games);
      * volume 6 reprints four earlier games (same body, new paper coordinate),
        adds four fresh closed games and leaves its last two games without an
        ENDGAME (the 待补尾局 / unfinished drafts);
      * every opening and every difficulty band is represented.
    """
    openings = list(GUIDE_OPENINGS)
    bands = list(GUIDE_BAND_COUNTS)
    stream = build_stream_magic()
    headers = 0
    closed = 0
    unfinished_refs: list[str] = []
    reprint_refs: list[str] = []
    canonical_refs: list[str] = []
    opening_refs: dict[str, list[str]] = {name: [] for name in openings}
    # Keep the generated (red, black, opening, moves, comment) per canonical ref
    # so reprints reproduce the body byte-for-byte.
    body_cache: dict[str, bytes] = {}

    def page_for(v: int, g: int) -> int:
        return 1 + (v - 1) * 60 + g * 4

    for v in range(1, 6):
        header = build_volume_header(v, page0=1 + (v - 1) * 60, page1=v * 60,
                                     title=f"名局导读·第{v}卷")
        body = b""
        for g in range(1, 11):
            opening = openings[(v + g) % len(openings)]
            band = bands[(v * 2 + g) % len(bands)]
            total = GUIDE_BAND_COUNTS[band]  # fixed counts keep every game inside its band
            red = GUIDE_RED_PLAYERS[(v + g) % len(GUIDE_RED_PLAYERS)]
            black = GUIDE_BLACK_PLAYERS[(v * 3 + g) % len(GUIDE_BLACK_PLAYERS)]
            ref = ref_for_guide(v, g)
            game_bytes = _guide_game(g, page_for(v, g), red, black, opening, total,
                                     seed=7000 + v * 100 + g)
            body_cache[ref] = game_bytes
            body += game_bytes
            headers += 1
            closed += 1
            canonical_refs.append(ref)
            opening_refs[opening].append(ref)
        segment, frame = _finish_volume(header, body, volume_no=v, next_volume=v + 1, seq=v)
        stream += segment + frame

    # Volume 6: 4 reprints + 4 fresh closed + 2 unfinished.
    v = 6
    header = build_volume_header(v, page0=301, page1=360, title="名局导读·第6卷")
    body = b""
    reprint_sources = [ref_for_guide(1, 1), ref_for_guide(2, 3), ref_for_guide(3, 5), ref_for_guide(4, 2)]
    for idx, src in enumerate(reprint_sources, start=1):
        g = idx
        # Rebuild the same body but under volume 6's numbering/page: the moves,
        # players and comment (the fingerprint inputs) stay identical.
        src_header_line, rest = body_cache[src].split(b"\n", 1)
        new_header = build_game_header(g, page=page_for(v, g),
                                       red=_kv(src_header_line, "red"),
                                       black=_kv(src_header_line, "black"),
                                       result=_kv(src_header_line, "result"),
                                       date=_kv(src_header_line, "date"),
                                       event=_kv(src_header_line, "event"))
        body += new_header + rest
        headers += 1
        closed += 1
        reprint_refs.append(ref_for_guide(v, g))

    for g in range(5, 9):  # four fresh closed games
        opening = openings[g % len(openings)]
        band = bands[g % len(bands)]
        total = GUIDE_BAND_COUNTS[band]
        red = GUIDE_RED_PLAYERS[g % len(GUIDE_RED_PLAYERS)]
        black = GUIDE_BLACK_PLAYERS[(g + 2) % len(GUIDE_BLACK_PLAYERS)]
        ref = ref_for_guide(v, g)
        game_bytes = _guide_game(g, page_for(v, g), red, black, opening, total,
                                 seed=9000 + g)
        body_cache[ref] = game_bytes
        body += game_bytes
        headers += 1
        closed += 1
        canonical_refs.append(ref)
        opening_refs[opening].append(ref)

    for g in (9, 10):  # two unfinished tail games: no ENDGAME
        opening = openings[g % len(openings)]
        red = GUIDE_RED_PLAYERS[g % len(GUIDE_RED_PLAYERS)]
        black = GUIDE_BLACK_PLAYERS[(g + 1) % len(GUIDE_BLACK_PLAYERS)]
        game_bytes = _guide_game(g, page_for(v, g), red, black, opening, 16,
                                 seed=9500 + g, closed=False)
        body += game_bytes
        headers += 1
        unfinished_refs.append(ref_for_guide(v, g))

    segment, frame = _finish_volume(header, body, volume_no=v, next_volume=v + 1, seq=v)
    stream += segment + frame

    expected = {
        "volumes": [1, 2, 3, 4, 5, 6],
        "total_game_headers": 60,
        "closed_game_count": 58,
        "unfinished_refs": unfinished_refs,
        "reprint_refs": reprint_refs,
        "reprint_sources": reprint_sources,
        "canonical_count": len(canonical_refs),
        "unique_body_count": len(canonical_refs),  # reprints collapse onto these
        "openings": opening_refs,
    }
    return GuideCorpus(
        stream=stream,
        volume_count=6,
        total_game_headers=headers,
        closed_game_count=closed,
        unfinished_refs=unfinished_refs,
        reprint_refs=reprint_refs,
        canonical_refs=canonical_refs,
        opening_refs=opening_refs,
        expected=expected,
    )


def ref_for_guide(v: int, g: int) -> str:
    return f"v{v:04d}-g{g:04d}"


def generate_large_guide_corpus(path: str | Path, *, games: int = 120_000,
                                volumes: int = 12, moves_per_game: int = 20) -> dict:
    """Write a deterministic multi-volume corpus of ~``games`` closed games.

    Used for the headline search target: four cores returning the first 30 hits
    from 120k games in under 1.6 seconds.  Every game is closed (carries
    ENDGAME) so all of them participate in search and recommendation.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    per_volume = games // volumes
    remainder = games - per_volume * volumes
    rng = random.Random(20260101)
    openings = list(GUIDE_OPENINGS)
    written = 0
    game_total = 0
    with path.open("wb") as fh:
        fh.write(build_stream_magic())
        for v in range(1, volumes + 1):
            count = per_volume + (1 if v <= remainder else 0)
            header = build_volume_header(
                v, page0=1 + (v - 1) * 50_000, page1=v * 50_000,
                title=f"十二万卷性能语料·第{v}卷",
            )
            segment = bytearray(header)
            for g in range(1, count + 1):
                opening = openings[(v + g) % len(openings)]
                red = GUIDE_RED_PLAYERS[rng.randrange(len(GUIDE_RED_PLAYERS))]
                black = GUIDE_BLACK_PLAYERS[rng.randrange(len(GUIDE_BLACK_PLAYERS))]
                n_moves = moves_per_game + rng.randrange(0, 8)
                moves = _guide_moves(opening, n_moves, seed=30_000 + v * 100_000 + g)
                gb = _guide_game(
                    g, page=1 + (g % 40_000), red=red, black=black,
                    opening=opening, total_moves=n_moves, seed=30_000 + v * 100_000 + g,
                    result=RESULTS[g % 3], event="性能语料十二万卷",
                )
                # _guide_game already builds the move list deterministically.
                segment += gb
                game_total += 1
            frame = build_boundary_frame(
                volume_no=v, next_volume=v + 1, seq=v,
                digest=sha256_hex(bytes(segment)), length=len(segment),
            )
            fh.write(bytes(segment) + frame)
            written += len(segment) + len(frame)
    return {"path": str(path), "bytes": written, "games": game_total, "volumes": volumes}


def _kv(header_line: bytes, key: str) -> str:
    from .grammar import parse_kv_line
    fields = parse_kv_line(header_line + b"\n", b"@QV/GAME")
    return fields.get(key, "")
