"""Core domain models and stable reference helpers."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any


def ref_for(volume_no: int, game_no: int) -> str:
    """Canonical citable reference: the paper coordinate ``卷/局``.

    Game numbers restart at 1 in every volume, so a bare game number is not a
    stable identity.  References always carry the stream-confirmed volume.
    """
    return f"v{int(volume_no):04d}-g{int(game_no):04d}"


def parse_ref(ref: str) -> tuple[int, int]:
    if not isinstance(ref, str) or len(ref) != 11 or ref[0] != "v" or ref[5] != "-" or ref[6] != "g":
        raise ValueError(f"malformed qipu ref: {ref!r}")
    return int(ref[1:5]), int(ref[7:11])


def draft_key(session_id: str, volume_no: int, game_no: int | None) -> str:
    g = "pending" if game_no is None else f"g{game_no:04d}"
    return f"draft:{session_id}:v{int(volume_no):04d}:{g}"


@dataclass
class Move:
    n: int
    text: str
    offset: int  # absolute byte offset of the @QV/MOVE record start
    coord: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GameRecord:
    volume_no: int
    g: int  # 局号, per volume from 1
    page: int | None = None  # paper page (纸谱页号)
    red: str = ""
    black: str = ""
    result: str = ""
    date: str = ""
    event: str = ""
    moves: list[Move] = field(default_factory=list)
    comments: list[str] = field(default_factory=list)
    start_offset: int = -1
    end_offset: int = -1
    closed: bool = False
    closed_order: int | None = None  # global order in which ENDGAME arrived
    content_sha: str | None = None

    @property
    def ref(self) -> str:
        return ref_for(self.volume_no, self.g)

    @property
    def move_count(self) -> int:
        """Actual number of move records read from the score sheet."""
        return len(self.moves)

    @property
    def first_move_offset(self) -> int | None:
        return self.moves[0].offset if self.moves else None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["ref"] = self.ref
        d["move_count"] = self.move_count
        d["first_move_offset"] = self.first_move_offset
        return d


@dataclass
class Boundary:
    v: int
    to: int
    seq: int
    digest: str
    length: int
    start_offset: int
    end_offset: int


@dataclass
class VolumeRecord:
    v: int
    page0: int | None = None
    page1: int | None = None
    title: str = ""
    start_offset: int = -1
    end_offset: int = -1
    games: list[GameRecord] = field(default_factory=list)
    boundary: Boundary | None = None
    sealed: bool = False

    @property
    def index_file(self) -> str:
        return f"vol-{self.v:04d}.index.json"

    def game(self, g: int) -> GameRecord | None:
        for game in self.games:
            if game.g == g:
                return game
        return None

    def to_index_dict(self) -> dict[str, Any]:
        return {
            "format": "qipu-volume-index/1",
            "volume_no": self.v,
            "title": self.title,
            "paper_page_start": self.page0,
            "paper_page_end": self.page1,
            "start_offset": self.start_offset,
            "end_offset": self.end_offset,
            "sealed": self.sealed,
            "boundary": asdict(self.boundary) if self.boundary else None,
            "game_count": len(self.games),
            "games": [
                {
                    "ref": game.ref,
                    "game_no": game.g,
                    "paper_page": game.page,
                    "red": game.red,
                    "black": game.black,
                    "result": game.result,
                    "date": game.date,
                    "event": game.event,
                    "move_count": game.move_count,
                    "first_move_offset": game.first_move_offset,
                    "start_offset": game.start_offset,
                    "end_offset": game.end_offset,
                    "closed_order": game.closed_order,
                    "content_sha": game.content_sha,
                    "moves": [m.to_dict() for m in game.moves],
                    "comments": game.comments,
                }
                for game in self.games
            ],
        }


@dataclass
class SearchHit:
    kind: str  # "move" | "game" | "comment"
    ref: str
    volume_no: int
    volume_title: str
    page: int | None
    game_no: int
    red: str
    black: str
    move_no: int = 1
    move_text: str = ""
    offset: int | None = None
    snippet: str = ""
    score: int = 0

    def paper_coord(self) -> dict[str, Any]:
        return {
            "volume_no": self.volume_no,
            "volume_title": self.volume_title,
            "paper_page": self.page,
            "game_no": self.game_no,
            "move_no": self.move_no,
        }

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["paper"] = self.paper_coord()
        return d


@dataclass
class ClickTarget:
    ref: str
    volume_no: int
    volume_title: str
    paper_page: int | None
    game_no: int
    move_no: int
    move_text: str
    coord: str | None
    offset: int
    red: str
    black: str
    result: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CommitReport:
    volume_no: int
    index_path: str
    created: bool
    refs: list[str]
    segment_sha: str
    reason: str = "committed"  # committed | idempotent-replay | conflict

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ------------------------------------------------------------- guide (导读)
DIFFICULTY_BANDS: dict[str, tuple[int, int]] = {
    # 难度以实谱手数分档，区间为闭区间；None 表示不限。
    "入门": (0, 12),
    "中级": (13, 22),
    "高级": (23, 32),
    "名局": (33, 10**9),
}

PICK_RECOMMENDED = "recommended"   # 助手荐局，等待编辑复核
PICK_REVIEWED = "reviewed"         # 编辑已点回全部关键手
PICK_APPROVED = "approved"         # 批准入册
PICK_REJECTED = "rejected"         # 驳回，不入册


@dataclass
class CoachProfile:
    """教练定的导读口径：布局关键词（AND）+ 难度手数区间。"""
    name: str = "default"
    opening_keywords: list[str] = field(default_factory=list)
    min_moves: int | None = None
    max_moves: int | None = None
    difficulty: str = ""
    limit: int = 30

    def __post_init__(self) -> None:
        if self.difficulty:
            if self.difficulty not in DIFFICULTY_BANDS:
                raise ValueError(
                    f"unknown difficulty {self.difficulty!r}; choose from {sorted(DIFFICULTY_BANDS)}"
                )
            band_lo, band_hi = DIFFICULTY_BANDS[self.difficulty]
            if self.min_moves is None:
                self.min_moves = band_lo
            if self.max_moves is None:
                self.max_moves = band_hi

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CoachProfile":
        keywords = data.get("opening_keywords") or []
        if isinstance(keywords, str):
            keywords = [k for k in keywords.split() if k]
        return cls(
            name=str(data.get("name", "default")),
            opening_keywords=[str(k) for k in keywords],
            min_moves=None if data.get("min_moves") is None else int(data["min_moves"]),
            max_moves=None if data.get("max_moves") is None else int(data["max_moves"]),
            difficulty=str(data.get("difficulty", "") or "").strip(),
            limit=int(data.get("limit", 30) or 30),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GuidePick:
    pick_id: str
    ref: str
    fingerprint: str
    volume_no: int
    game_no: int
    paper_page: int | None
    red: str
    black: str
    result: str
    move_count: int
    difficulty: str
    opening_keywords: list[str]
    key_moves: list[int]
    reprint_refs: list[str]
    status: str = PICK_RECOMMENDED
    reviewed_moves: list[int] = field(default_factory=list)
    coach: str = "default"
    created_at: str = ""
    updated_at: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ParseSnapshot:
    total_bytes: int
    open_volume_nos: list[int]
    current_volume: dict[str, Any] | None
    current_game: dict[str, Any] | None
    closed_games: list[dict[str, Any]]
    pending_line: str
    pending_frame: str | None
    event_count: int
    finished: bool
    partial_volume_header: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
