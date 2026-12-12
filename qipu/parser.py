"""Byte-exact incremental parser for qipu-stream/1.

The scanner keeps every unprocessed byte in a contiguous buffer and only emits
complete records / frames.  Feeding the same bytes in any chunking (including
one byte at a time, or a split in the middle of a commentary escape, a boundary
frame or a game number) therefore yields the same model and offsets as one
whole-file parse.

A prefix that ends inside a token is simply retained as the parser's pending
tail and exposed through :meth:`IncrementalParser.preview`; it never creates a
half volume in the model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterator

from .grammar import (
    FORMAT_VERSION,
    FRAME_INTRO,
    FRAME_TERM,
    STREAM_MAGIC,
    TAG_COMMENT,
    TAG_ENDGAME,
    TAG_GAME,
    TAG_MOVE,
    TAG_VOLUME,
    _parse_raw_kv,
    decode_escape,
    parse_int_field,
    parse_kv_line,
    sha256_hex,
)
from .model import (
    Boundary,
    GameRecord,
    Move,
    ParseSnapshot,
    VolumeRecord,
    ref_for,
)
from .errors import DigestMismatch, FormatError

TAG_STREAM_B = STREAM_MAGIC.encode("ascii")
TAG_VOLUME_B = TAG_VOLUME.encode("ascii")
TAG_GAME_B = TAG_GAME.encode("ascii")
TAG_MOVE_B = TAG_MOVE.encode("ascii")
TAG_COMMENT_B = TAG_COMMENT.encode("ascii")
TAG_ENDGAME_B = TAG_ENDGAME.encode("ascii")


@dataclass
class ParseEvent:
    kind: str
    offset: int
    data: dict[str, Any] = field(default_factory=dict)


def parse_all(data: bytes | bytearray) -> "IncrementalParser":
    parser = IncrementalParser()
    parser.feed(bytes(data))
    parser.finish()
    return parser


class IncrementalParser:
    """Stateful parser; call :meth:`feed` with arbitrary byte chunks."""

    def __init__(self, *, record_events: bool = False, keep_event_log: bool = False) -> None:
        self.raw = bytearray()
        self.consumed = 0
        self.volumes: list[VolumeRecord] = []
        self.closed_order: list[tuple[int, int, str]] = []
        self.events: list[ParseEvent] = []
        # Per-move events are allocations on the million-move hot path; bulk
        # parsing keeps the model only and consumes structural state instead.
        self.record_events = record_events
        self.keep_event_log = keep_event_log
        self.warnings: list[str] = []
        self.finished = False
        self.stream_version: int | None = None
        self._current_volume: VolumeRecord | None = None
        self._current_game: GameRecord | None = None
        self._volume_by_no_map: dict[int, VolumeRecord] = {}
        self._game_by_ref: dict[str, GameRecord] = {}
        self._emitted: list[ParseEvent] = []

    # ------------------------------------------------------------------ input
    def feed(self, data: bytes | bytearray) -> list[ParseEvent]:
        if self.finished:
            raise FormatError("parser already finished; create a new parser for more input")
        self._emitted = []
        self.raw.extend(data)
        self._pump()
        return self._emitted

    def finish(self) -> list[ParseEvent]:
        if self.finished:
            return []
        self._emitted = []
        self._pump()
        if self.consumed < len(self.raw):
            line = bytes(self.raw[self.consumed:])
            start = self.consumed
            self._handle_line(line, start, len(self.raw))
            self.consumed = len(self.raw)
        self.finished = True
        return self._emitted

    # ----------------------------------------------------------------- pump
    def _pump(self) -> None:
        raw = self.raw
        while self.consumed < len(raw):
            start = self.consumed
            if raw[start] == 0x1B:
                if not self._pump_frame(start):
                    break  # partial frame/introducer: wait for more bytes
                continue
            nl = raw.find(b"\n", start)
            if nl == -1:
                break  # incomplete physical line (half header / half 局号 / escape)
            line = bytes(raw[start:nl])
            self._handle_line(line, start, nl + 1)
            self.consumed = nl + 1

    def _pump_frame(self, start: int) -> bool:
        """Process one frame at ``start``. Return False when more bytes are needed."""
        raw = self.raw
        avail = len(raw) - start
        intro_len = len(FRAME_INTRO)
        if avail < intro_len:
            # A prefix of the introducer may have arrived (e.g. only ESC).
            if bytes(raw[start:]) == FRAME_INTRO[:avail]:
                return False
            raise FormatError(f"invalid escape introducer at byte offset {start}")
        if not raw.startswith(FRAME_INTRO, start):
            raise FormatError(f"invalid escape frame at byte offset {start}: {bytes(raw[start:start + 8])!r}")
        term = raw.find(FRAME_TERM, start + intro_len)
        if term == -1:
            return False  # frame payload / terminator still arriving
        end = term + len(FRAME_TERM)
        payload = bytes(raw[start + intro_len:term])
        self._handle_frame(payload, start, end)
        self.consumed = end
        return True

    # ------------------------------------------------------------- handlers
    def _emit(self, kind: str, offset: int, **data: Any) -> ParseEvent | None:
        if not self.record_events:
            return None
        event = ParseEvent(kind=kind, offset=offset, data=data)
        self._emitted.append(event)
        if self.keep_event_log:
            self.events.append(event)
        return event

    def _volume_by_no(self, v: int) -> VolumeRecord | None:
        return self._volume_by_no_map.get(v)

    def _handle_line(self, line: bytes, start: int, next_offset: int) -> None:
        if line.endswith(b"\r"):
            line = line[:-1]
        if not line.strip():
            return
        if line.startswith(TAG_STREAM_B):
            fields = parse_kv_line(line, TAG_STREAM_B)
            self.stream_version = parse_int_field(fields, "ver", required=False, default=FORMAT_VERSION)
            self._emit("stream_magic", start, version=self.stream_version)
            return
        if line.startswith(TAG_VOLUME_B):
            self._handle_volume_line(line, start)
            return
        if line.startswith(TAG_GAME_B):
            self._handle_game_line(line, start)
            return
        if line.startswith(TAG_MOVE_B):
            self._handle_move_line(line, start)
            return
        if line.startswith(TAG_COMMENT_B):
            self._handle_comment_line(line)
            return
        if line.startswith(TAG_ENDGAME_B):
            self._handle_endgame(start, next_offset)
            return
        if line.startswith(b"@QV/"):
            raise FormatError(f"unknown qipu record at offset {start}: {line[:60]!r}")
        self.warnings.append(f"non-qipu line ignored at offset {start}: {line[:60]!r}")
        self._emit("foreign_line", start, text=line[:120].decode("utf-8", "replace"))

    def _handle_volume_line(self, line: bytes, start: int) -> None:
        fields = parse_kv_line(line, TAG_VOLUME_B)
        v = parse_int_field(fields, "v")
        if v in self._volume_by_no_map:
            raise FormatError(f"duplicate volume header v={v} at offset {start}")
        vol = VolumeRecord(
            v=v,
            page0=parse_int_field(fields, "page0", required=False),
            page1=parse_int_field(fields, "page1", required=False),
            title=fields.get("title", ""),
            start_offset=start,
        )
        self.volumes.append(vol)
        self._volume_by_no_map[v] = vol
        self._current_volume = vol
        self._current_game = None
        self._emit("volume_open", start, volume_no=v)

    def _handle_game_line(self, line: bytes, start: int) -> None:
        vol = self._current_volume
        if vol is None:
            raise FormatError(f"GAME record before any VOLUME header at offset {start}")
        fields = parse_kv_line(line, TAG_GAME_B)
        g = parse_int_field(fields, "g")
        ref = ref_for(vol.v, g)
        if ref in self._game_by_ref:
            raise FormatError(f"duplicate game number g={g} in volume v={vol.v} at offset {start}")
        game = GameRecord(
            volume_no=vol.v,
            g=g,
            page=parse_int_field(fields, "page", required=False),
            red=fields.get("red", ""),
            black=fields.get("black", ""),
            result=fields.get("result", ""),
            date=fields.get("date", ""),
            event=fields.get("event", ""),
            start_offset=start,
        )
        vol.games.append(game)
        self._game_by_ref[ref] = game
        self._current_game = game
        self._emit("game_open", start, volume_no=vol.v, game_no=g, ref=ref)

    def _handle_move_line(self, line: bytes, start: int) -> None:
        game = self._current_game
        if game is None:
            raise FormatError(f"MOVE record outside a GAME at offset {start}")
        # Fast path for the hottest record: @QV/MOVE\tn=<n>\ttext=<text>[\tcoord=<c>]
        rest = line[len(TAG_MOVE_B) + 1:]
        tab = rest.find(b"\t")
        if tab < 2 or rest[0:2] != b"n=":
            fields = parse_kv_line(line, TAG_MOVE_B)
            n = parse_int_field(fields, "n")
            text = fields.get("text", "")
            coord = fields.get("coord") or None
        else:
            n = int(rest[2:tab])
            rest = rest[tab + 1:]
            coord = None
            if rest.startswith(b"text="):
                rest = rest[5:]
            tab2 = rest.find(b"\t")
            if tab2 == -1:
                text_b = rest
            else:
                text_b = rest[:tab2]
                coord_part = rest[tab2 + 1:]
                if coord_part.startswith(b"coord="):
                    coord = coord_part[len(b"coord="):].decode("utf-8") or None
            text = text_b.decode("utf-8")
            if b"\\" in text_b:
                text = decode_escape(text)
        game.moves.append(Move(n=n, text=text, offset=start, coord=coord))
        self._emit("move", start, volume_no=game.volume_no, game_no=game.g, n=n, text=text)

    def _handle_comment_line(self, line: bytes) -> None:
        game = self._current_game
        if game is None:
            raise FormatError("COMMENT record outside a GAME")
        body = line[len(TAG_COMMENT_B):]
        if body[:1] == b"\t":
            body = body[1:]
        text = decode_escape(body.decode("utf-8"))
        game.comments.append(text)
        self._emit("comment", 0, volume_no=game.volume_no, game_no=game.g, length=len(text))

    def _handle_endgame(self, start: int, next_offset: int) -> None:
        game = self._current_game
        if game is None:
            raise FormatError(f"ENDGAME without open game at offset {start}")
        game.closed = True
        game.end_offset = next_offset
        order = len(self.closed_order) + 1
        game.closed_order = order
        self.closed_order.append((game.volume_no, game.g, game.ref))
        self._current_game = None
        self._emit(
            "game_closed",
            start,
            volume_no=game.volume_no,
            game_no=game.g,
            ref=game.ref,
            closed_order=order,
            move_count=game.move_count,
            first_move_offset=game.first_move_offset,
        )

    def _handle_frame(self, payload: bytes, start: int, end: int) -> None:
        fields = _parse_raw_kv(payload)
        try:
            v = int(fields["v"])
            to = int(fields["to"])
            seq = int(fields["seq"])
            digest = fields["digest"]
            length = int(fields["bytes"])
        except (KeyError, ValueError) as exc:
            raise FormatError(f"malformed boundary frame at offset {start}: {payload!r}") from exc
        vol = self._volume_by_no(v)
        boundary = Boundary(v=v, to=to, seq=seq, digest=digest, length=length, start_offset=start, end_offset=end)
        if vol is None:
            self._emit("boundary_orphan", start, volume_no=v)
            raise FormatError(f"boundary frame for unknown volume v={v} at offset {start}")
        if vol.sealed:
            if vol.boundary is not None and vol.boundary.digest != digest:
                raise FormatError(
                    f"retransmitted boundary for v={v} disagrees with the sealed digest "
                    f"({vol.boundary.digest[:12]} != {digest[:12]})"
                )
            vol.boundary = boundary
            vol.end_offset = end
            self._emit("boundary_replay", end, volume_no=v, seq=seq, digest=digest)
            return
        segment = bytes(self.raw[vol.start_offset:start])
        actual = sha256_hex(segment)
        if actual != digest:
            raise DigestMismatch(
                f"volume v={v} segment digest mismatch at boundary offset {start}: "
                f"expected {digest[:16]}, computed {actual[:16]}"
            )
        if len(segment) != length:
            raise DigestMismatch(f"volume v={v} segment length mismatch: frame says {length}, got {len(segment)}")
        vol.boundary = boundary
        vol.sealed = True
        vol.end_offset = end
        self._emit("volume_sealed", end, volume_no=v, seq=seq, digest=digest, length=length)

    # ------------------------------------------------------------- snapshots
    def preview(self) -> ParseSnapshot:
        pending = bytes(self.raw[self.consumed:])
        pending_line = ""
        pending_frame: str | None = None
        partial_volume: dict[str, Any] | None = None
        if pending:
            if pending[0] == 0x1B:
                pending_frame = pending.decode("utf-8", "replace")
            else:
                pending_line = pending.decode("utf-8", "replace")
                partial_volume = best_effort_volume_header(pending)
        cv = self._current_volume
        current_volume: dict[str, Any] | None = None
        if cv is not None:
            current_volume = {
                "volume_no": cv.v,
                "title": cv.title,
                "paper_page_start": cv.page0,
                "paper_page_end": cv.page1,
                "start_offset": cv.start_offset,
                "sealed": cv.sealed,
                "game_count": len(cv.games),
                "boundary_seq": cv.boundary.seq if cv.boundary else None,
            }
        cg = self._current_game
        current_game: dict[str, Any] | None = None
        if cg is not None:
            current_game = {
                "ref": cg.ref,
                "volume_no": cg.volume_no,
                "game_no": cg.g,
                "paper_page": cg.page,
                "red": cg.red,
                "black": cg.black,
                "move_count": cg.move_count,
                "last_move_text": cg.moves[-1].text if cg.moves else "",
                "first_move_offset": cg.first_move_offset,
                "comments": list(cg.comments),
            }
        closed = [
            {
                "closed_order": order,
                "volume_no": v,
                "game_no": g,
                "ref": ref,
                "move_count": (gm.move_count if (gm := self._game_by_ref.get(ref)) else 0),
                "first_move_offset": (gm.first_move_offset if gm else None),
            }
            for order, (v, g, ref) in enumerate(self.closed_order, start=1)
        ]
        return ParseSnapshot(
            total_bytes=len(self.raw),
            open_volume_nos=[vol.v for vol in self.volumes if not vol.sealed],
            current_volume=current_volume,
            current_game=current_game,
            closed_games=closed,
            pending_line=pending_line,
            pending_frame=pending_frame,
            event_count=len(self.events),
            finished=self.finished,
            partial_volume_header=partial_volume,
        )


def best_effort_volume_header(pending: bytes) -> dict[str, Any] | None:
    """Best-effort decode of a half-received ``@QV/VOL`` line for preview."""
    tag = TAG_VOLUME.encode("ascii")
    if not pending.startswith(tag[: min(len(tag), max(1, len(pending)))]):
        # Only surface when the fragment plausibly starts the volume tag.
        if not tag.startswith(pending[: min(len(pending), len(tag))]):
            return None
    if not pending.startswith(tag):
        return {"partial": True, "raw": pending.decode("utf-8", "replace")}
    body = pending[len(tag):]
    if body[:1] == b"\t":
        body = body[1:]
    fields: dict[str, str] = {}
    for part in body.split(b"\t"):
        key, sep, value = part.partition(b"=")
        if sep and key:
            try:
                fields[key.decode("ascii")] = decode_escape(value.decode("utf-8", "replace"))
            except UnicodeDecodeError:
                fields[key.decode("ascii", "replace")] = value.decode("utf-8", "replace")
    if "v" not in fields:
        return {"partial": True, "raw": pending.decode("utf-8", "replace"), "fields": fields}
    try:
        v = int(fields["v"])
    except ValueError:
        return {"partial": True, "raw": pending.decode("utf-8", "replace"), "fields": fields}
    return {
        "partial": True,
        "volume_no": v,
        "title": fields.get("title", ""),
        "paper_page_start": _maybe_int(fields.get("page0")),
        "paper_page_end": _maybe_int(fields.get("page1")),
        "raw": pending.decode("utf-8", "replace"),
    }


def _maybe_int(value: str | None) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except ValueError:
        return None


# ----------------------------------------------------------------- signature
def canonical_signature(data: bytes | bytearray | IncrementalParser) -> tuple[Any, ...]:
    """Chunking-independent structural reference used by cut-consistency checks."""
    parser = data if isinstance(data, IncrementalParser) else parse_all(bytes(data))
    volumes: list[tuple[Any, ...]] = []
    for vol in parser.volumes:
        games: list[tuple[Any, ...]] = []
        for game in vol.games:
            moves = tuple((m.n, m.text, m.coord, m.offset) for m in game.moves)
            games.append(
                (
                    game.g,
                    game.page,
                    game.red,
                    game.black,
                    game.result,
                    game.date,
                    game.event,
                    game.start_offset,
                    game.end_offset,
                    game.closed,
                    game.closed_order,
                    moves,
                    tuple(game.comments),
                )
            )
        volumes.append(
            (
                vol.v,
                vol.page0,
                vol.page1,
                vol.title,
                vol.start_offset,
                vol.end_offset,
                vol.sealed,
                None if vol.boundary is None else (
                    vol.boundary.v,
                    vol.boundary.to,
                    vol.boundary.seq,
                    vol.boundary.digest,
                    vol.boundary.length,
                    vol.boundary.start_offset,
                    vol.boundary.end_offset,
                ),
                tuple(games),
            )
        )
    return (
        tuple(volumes),
        tuple(parser.closed_order),
    )


@dataclass
class CutReport:
    ok: bool
    tested: int
    failures: list[dict[str, Any]] = field(default_factory=list)
    byte_by_byte_ok: bool = True

    def raise_if_failed(self) -> None:
        if not self.ok:
            detail = "; ".join(f"cut={f['cut']}: {f['reason']}" for f in self.failures[:5])
            raise AssertionError(f"chunk-cut inconsistency across {self.tested} cuts: {detail}")


def check_chunk_cuts(
    data: bytes | bytearray,
    *,
    every_two_chunk: bool = False,
    token_cuts: bool = True,
    byte_by_byte: bool = False,
    max_failures: int = 20,
) -> CutReport:
    """Re-parse ``data`` under adversarial chunking and compare to whole parse."""
    data = bytes(data)
    reference = canonical_signature(data)
    report = CutReport(ok=True, tested=0)

    def compare(cut: int, chunks: list[bytes], label: str) -> None:
        report.tested += 1
        try:
            parser = IncrementalParser()
            for chunk in chunks:
                parser.feed(chunk)
            parser.finish()
            sig = canonical_signature(parser)
        except Exception as exc:  # noqa: BLE001 - record every divergence
            report.ok = False
            if len(report.failures) < max_failures:
                report.failures.append({"cut": cut, "label": label, "reason": f"raised {type(exc).__name__}: {exc}"})
            return
        if sig != reference:
            report.ok = False
            if len(report.failures) < max_failures:
                report.failures.append({"cut": cut, "label": label, "reason": "signature differs from whole-file parse"})

    if every_two_chunk:
        for c in range(len(data) + 1):
            compare(c, [data[:c], data[c:]], "two-chunk")

    if token_cuts:
        for c in _sensitive_cut_positions(data):
            compare(c, [data[:c], data[c:]], "sensitive-token")

    if byte_by_byte:
        parser = IncrementalParser()
        for i, b in enumerate(data):
            parser.feed(bytes([b]))
        parser.finish()
        report.tested += 1
        if canonical_signature(parser) != reference:
            report.byte_by_byte_ok = False
            report.ok = False
            report.failures.append({"cut": -1, "label": "byte-by-byte", "reason": "signature differs"})

    return report


def _sensitive_cut_positions(data: bytes) -> Iterator[int]:
    """All byte positions inside every cut-sensitive lexical token."""
    positions: set[int] = set()
    # Boundary frames (whole span, every byte).
    search_from = 0
    while True:
        i = data.find(FRAME_INTRO, search_from)
        if i == -1:
            break
        term = data.find(FRAME_TERM, i + len(FRAME_INTRO))
        end = len(data) if term == -1 else term + len(FRAME_TERM)
        positions.update(range(i, min(end, len(data)) + 1))
        search_from = i + len(FRAME_INTRO)
    # Game-number fields: g=<digits> inside GAME records.
    for marker in (b"\t g=", b"\tg="):
        start = 0
        while True:
            i = data.find(marker, start)
            if i == -1:
                break
            value_start = i + len(marker)
            j = value_start
            while j < len(data) and 0x30 <= data[j] <= 0x39:
                j += 1
            positions.update(range(i, min(j + 1, len(data) + 1)))
            start = j
    # Commentary escape sequences: backslash followed by an escape letter.
    i = 0
    while i < len(data):
        if data[i] == 0x5C and i + 1 < len(data) and chr(data[i + 1]) in "ntre\\":
            positions.update((i, i + 1))
            i += 2
        else:
            i += 1
    # Volume header lines: every position of the tag and the v= field.
    for tag in (TAG_VOLUME.encode(), TAG_GAME.encode()):
        start = 0
        while True:
            i = data.find(tag, start)
            if i == -1:
                break
            nl = data.find(b"\n", i)
            line_end = len(data) if nl == -1 else nl + 1
            positions.update(range(i, min(i + len(tag), line_end)))
            if tag == TAG_VOLUME.encode():
                vs = data.find(b"v=", i + len(tag))
                if vs != -1 and vs < line_end:
                    j = vs + 2
                    while j < line_end and 0x30 <= data[j] <= 0x39:
                        j += 1
                    positions.update(range(vs, min(j + 1, line_end)))
            start = line_end
    yield from sorted(p for p in positions if 0 <= p <= len(data))
