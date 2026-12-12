"""Qipu multi-volume game-record reader.

The package implements a byte-exact streaming parser for the ``qipu-stream/1``
format, an isolated committed index / draft zone, stable paper-coordinate
references, search with move-level anchors and a small web reader.

Heavy scenario/fixture modules are imported lazily as submodules:

* :mod:`qipu.parser` -- incremental byte parser and cut-consistency checks
* :mod:`qipu.store` -- :class:`Library`, SQLite index and draft isolation
* :mod:`qipu.fixtures` -- deterministic test corpora
* :mod:`qipu.acceptance` -- executable end-to-end acceptance scenario
* :mod:`qipu.cli` -- ``python3 -m qipu ...`` command line
* :mod:`qipu.webapp` -- web reader server
"""

from .model import (
    ClickTarget,
    CommitReport,
    GameRecord,
    Move,
    ParseSnapshot,
    SearchHit,
    VolumeRecord,
    CoachProfile,
    GuidePick,
    DIFFICULTY_BANDS,
    PICK_RECOMMENDED,
    PICK_REVIEWED,
    PICK_APPROVED,
    PICK_REJECTED,
    ref_for,
    parse_ref,
    draft_key,
)
from .grammar import (
    FORMAT_NAME,
    FORMAT_VERSION,
    STREAM_MAGIC,
    TAG_VOLUME,
    TAG_GAME,
    TAG_MOVE,
    TAG_COMMENT,
    TAG_ENDGAME,
    FRAME_INTRO,
    FRAME_TERM,
    build_boundary_frame,
    encode_escape,
    decode_escape,
    parse_kv_line,
)
from .parser import IncrementalParser, parse_all, canonical_signature, check_chunk_cuts
from .store import Library, IngestSession, IngestResult
from .guide import GuideStore, body_fingerprint, run_guide_catalog, guide_cut_positions
from .errors import QipuError, FormatError, DigestMismatch, VolumeConflict, UnknownRef, DraftIsolationError

__all__ = [
    "ClickTarget",
    "CommitReport",
    "GameRecord",
    "Move",
    "ParseSnapshot",
    "SearchHit",
    "VolumeRecord",
    "CoachProfile",
    "GuidePick",
    "DIFFICULTY_BANDS",
    "PICK_RECOMMENDED",
    "PICK_REVIEWED",
    "PICK_APPROVED",
    "PICK_REJECTED",
    "ref_for",
    "parse_ref",
    "draft_key",
    "FORMAT_NAME",
    "FORMAT_VERSION",
    "STREAM_MAGIC",
    "TAG_VOLUME",
    "TAG_GAME",
    "TAG_MOVE",
    "TAG_COMMENT",
    "TAG_ENDGAME",
    "FRAME_INTRO",
    "FRAME_TERM",
    "build_boundary_frame",
    "encode_escape",
    "decode_escape",
    "parse_kv_line",
    "IncrementalParser",
    "parse_all",
    "canonical_signature",
    "check_chunk_cuts",
    "Library",
    "IngestSession",
    "IngestResult",
    "GuideStore",
    "body_fingerprint",
    "run_guide_catalog",
    "guide_cut_positions",
    "QipuError",
    "FormatError",
    "DigestMismatch",
    "VolumeConflict",
    "UnknownRef",
    "DraftIsolationError",
]

__version__ = "1.0.0"
