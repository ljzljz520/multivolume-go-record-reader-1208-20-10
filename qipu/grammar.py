"""Wire grammar for ``qipu-stream/1``.

The stream is UTF-8 text.  Structural records are line based and start with a
fixed ``@QV/`` tag, so separator wording that merely occurs inside a commentary
payload can never start a volume.

The volume boundary is a separate *escape frame* introduced by byte ``0x1B``
(ESC) and terminated by ``ESC \\``.  Inside text fields the backslash escape
layer protects tabs, newlines, backslashes and the ESC introducer itself
(``\\e``).  Every lexical token may be split across arbitrary chunk boundaries;
the incremental parser in :mod:`qipu.parser` keeps partial tokens buffered.
"""

from __future__ import annotations

import hashlib

FORMAT_NAME = "qipu-stream"
FORMAT_VERSION = 1

STREAM_MAGIC = "@QV/STREAM"
TAG_VOLUME = "@QV/VOL"
TAG_GAME = "@QV/GAME"
TAG_MOVE = "@QV/MOVE"
TAG_COMMENT = "@QV/COMMENT"
TAG_ENDGAME = "@QV/ENDGAME"

LINE_SEP = b"\n"
FRAME_INTRO = b"\x1bQVB"
FRAME_TERM = b"\x1b\\"

# Text escapes used inside key=value fields and COMMENT bodies.
_ESCAPE_MAP = {
    "\\": "\\",
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "e": "\x1b",
}
_UNESCAPE_MAP = {v: k for k, v in _ESCAPE_MAP.items()}


def encode_escape(text: str) -> str:
    """Escape a logical text value for one physical record line."""
    out: list[str] = []
    for ch in text:
        if ch in _UNESCAPE_MAP:
            out.append("\\" + _UNESCAPE_MAP[ch])
        else:
            out.append(ch)
    return "".join(out)


def decode_escape(text: str) -> str:
    """Decode :func:`encode_escape` output.

    A trailing backslash is returned verbatim so a value split mid-escape at a
    chunk boundary can be re-decoded once the rest arrives (the parser only
    decodes complete physical records, but preview uses this too).
    """
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            out.append(_ESCAPE_MAP.get(nxt, nxt))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def parse_kv_line(line: bytes, tag: bytes) -> dict[str, str]:
    """Parse ``TAG\\tk=v\\tk=v`` into a dict; text values are unescaped."""
    if line.endswith(b"\n"):
        line = line[:-1]
    if line.endswith(b"\r"):
        line = line[:-1]
    if not line.startswith(tag):
        raise ValueError(f"expected line starting with {tag!r}, got {line[:40]!r}")
    body = line[len(tag):]
    if body[:1] == b"\t":
        body = body[1:]
    elif body:
        raise ValueError(f"malformed record (missing tab after {tag.decode()}): {line[:60]!r}")
    fields: dict[str, str] = {}
    for part in body.split(b"\t"):
        if not part:
            continue
        key, sep, raw_value = part.partition(b"=")
        if not sep:
            raise ValueError(f"malformed field {part!r} in {tag.decode()} record")
        value = raw_value.decode("utf-8")
        if "\\" in value:
            value = decode_escape(value)
        fields[key.decode("ascii")] = value
    return fields


def parse_int_field(fields: dict[str, str], key: str, *, required: bool = True, default: int | None = None) -> int | None:
    if key not in fields or fields[key] == "":
        if required:
            raise ValueError(f"missing required field {key!r}")
        return default
    try:
        return int(fields[key])
    except ValueError as exc:
        raise ValueError(f"field {key!r} is not an integer: {fields[key]!r}") from exc


def build_boundary_frame(*, volume_no: int, next_volume: int, seq: int, digest: str, length: int) -> bytes:
    payload = (
        f"v={int(volume_no)}\t"
        f"to={int(next_volume)}\t"
        f"seq={int(seq)}\t"
        f"digest={digest}\t"
        f"bytes={int(length)}"
    ).encode("utf-8")
    return FRAME_INTRO + payload + FRAME_TERM


def _parse_raw_kv(payload: bytes) -> dict[str, str]:
    fields: dict[str, str] = {}
    for part in payload.split(b"\t"):
        key, sep, value = part.partition(b"=")
        if not sep:
            raise ValueError(f"malformed boundary payload: {payload!r}")
        fields[key.decode("ascii")] = value.decode("utf-8")
    return fields


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_stream_magic() -> bytes:
    return f"{STREAM_MAGIC}\tver={FORMAT_VERSION}\n".encode("utf-8")


def build_volume_header(volume_no: int, *, page0: int | None, page1: int | None, title: str) -> bytes:
    parts = [f"v={volume_no}"]
    if page0 is not None:
        parts.append(f"page0={page0}")
    if page1 is not None:
        parts.append(f"page1={page1}")
    if title:
        parts.append(f"title={encode_escape(title)}")
    return (f"{TAG_VOLUME}\t" + "\t".join(parts) + "\n").encode("utf-8")


def build_game_header(
    game_no: int,
    *,
    page: int | None,
    red: str,
    black: str,
    result: str = "",
    date: str = "",
    event: str = "",
) -> bytes:
    parts = [f"g={game_no}"]
    if page is not None:
        parts.append(f"page={page}")
    parts.append(f"red={encode_escape(red)}")
    parts.append(f"black={encode_escape(black)}")
    if result:
        parts.append(f"result={encode_escape(result)}")
    if date:
        parts.append(f"date={encode_escape(date)}")
    if event:
        parts.append(f"event={encode_escape(event)}")
    return (f"{TAG_GAME}\t" + "\t".join(parts) + "\n").encode("utf-8")


def build_move(n: int, text: str, coord: str | None = None) -> bytes:
    line = f"{TAG_MOVE}\tn={n}\ttext={encode_escape(text)}"
    if coord:
        line += f"\tcoord={coord}"
    return (line + "\n").encode("utf-8")


def build_comment(text: str) -> bytes:
    return f"{TAG_COMMENT}\t{encode_escape(text)}\n".encode("utf-8")


def build_endgame() -> bytes:
    return TAG_ENDGAME.encode("ascii") + b"\n"
