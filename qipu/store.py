"""Committed index/store plus the isolated draft zone.

Isolation decision (the pending-index vs citable-body boundary):

* **Committed zone** ``<store>/index.sqlite`` + ``volume-index/vol-XXXX.index.json``
  + ``games/vXXXX-gYYYY.json``.  A volume enters this zone only after its
  boundary escape frame is parsed and its segment SHA-256 verifies.  References
  are paper coordinates ``v<卷>-g<局>`` and are content/order stable:
  retransmitting a boundary with the same digest is a no-op and never rewrites
  an index document or changes a reference.  A different digest for an already
  committed volume number raises :class:`VolumeConflict` instead of overwriting.
* **Draft zone** ``<store>/draft/<session-id>/`` holds the raw preview snapshot
  and quarantine log for routes that arrive outside the authoritative byte
  stream.  Draft identifiers use the ``draft:<session>:v..:g..`` namespace and
  can never be returned by :meth:`Library.search` or resolved as citable bodies.
* **Pins** are reader-side associations (``pins`` table): they may point at one
  draft key and one committed ref, but they never merge index namespaces.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .errors import DraftIsolationError, UnknownRef, VolumeConflict
from .model import (
    ClickTarget,
    CommitReport,
    GameRecord,
    GuidePick,
    Move,
    ParseSnapshot,
    PICK_APPROVED,
    PICK_RECOMMENDED,
    PICK_REJECTED,
    PICK_REVIEWED,
    SearchHit,
    VolumeRecord,
    draft_key,
    parse_ref,
    ref_for,
)
from .parser import IncrementalParser


def _guide_helpers():
    # Lazy import: qipu.guide imports symbols back from this module.
    from . import guide
    return guide


SCHEMA = """
CREATE TABLE IF NOT EXISTS volumes (
    volume_no      INTEGER PRIMARY KEY,
    title          TEXT NOT NULL DEFAULT '',
    page0          INTEGER,
    page1          INTEGER,
    segment_sha    TEXT NOT NULL,
    segment_bytes  INTEGER NOT NULL,
    boundary_seq   INTEGER,
    index_file     TEXT NOT NULL,
    source         TEXT NOT NULL DEFAULT '',
    committed_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS games (
    ref              TEXT PRIMARY KEY,
    volume_no        INTEGER NOT NULL,
    g                INTEGER NOT NULL,
    page             INTEGER,
    red              TEXT NOT NULL DEFAULT '',
    black            TEXT NOT NULL DEFAULT '',
    result           TEXT NOT NULL DEFAULT '',
    date             TEXT NOT NULL DEFAULT '',
    event            TEXT NOT NULL DEFAULT '',
    move_count       INTEGER NOT NULL,
    first_move_offset INTEGER,
    start_offset     INTEGER NOT NULL,
    end_offset       INTEGER NOT NULL,
    body_file        TEXT NOT NULL,
    content_sha      TEXT NOT NULL,
    closed           INTEGER NOT NULL DEFAULT 1,
    search_text      TEXT NOT NULL,
    UNIQUE(volume_no, g)
);
CREATE INDEX IF NOT EXISTS idx_games_volume ON games(volume_no);
CREATE INDEX IF NOT EXISTS idx_games_page ON games(page);
CREATE INDEX IF NOT EXISTS idx_games_closed ON games(closed);
CREATE TABLE IF NOT EXISTS moves (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ref     TEXT NOT NULL,
    n       INTEGER NOT NULL,
    text    TEXT NOT NULL,
    coord   TEXT,
    offset  INTEGER NOT NULL,
    UNIQUE(ref, n)
);
CREATE INDEX IF NOT EXISTS idx_moves_text ON moves(text);
CREATE TABLE IF NOT EXISTS pins (
    pin_id       TEXT PRIMARY KEY,
    source_key   TEXT NOT NULL,
    target_ref   TEXT NOT NULL,
    target_move  INTEGER NOT NULL DEFAULT 1,
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS guide_picks (
    pick_id          TEXT PRIMARY KEY,
    ref              TEXT NOT NULL UNIQUE,
    fingerprint      TEXT NOT NULL,
    volume_no        INTEGER NOT NULL,
    game_no          INTEGER NOT NULL,
    paper_page       INTEGER,
    red              TEXT NOT NULL DEFAULT '',
    black            TEXT NOT NULL DEFAULT '',
    result           TEXT NOT NULL DEFAULT '',
    move_count       INTEGER NOT NULL,
    difficulty       TEXT NOT NULL DEFAULT '',
    opening_keywords TEXT NOT NULL DEFAULT '[]',
    key_moves        TEXT NOT NULL DEFAULT '[]',
    reprint_refs     TEXT NOT NULL DEFAULT '[]',
    status           TEXT NOT NULL DEFAULT 'recommended',
    reviewed_moves   TEXT NOT NULL DEFAULT '[]',
    coach            TEXT NOT NULL DEFAULT 'default',
    note             TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_guide_fp ON guide_picks(fingerprint);
CREATE INDEX IF NOT EXISTS idx_guide_status ON guide_picks(status);
CREATE INDEX IF NOT EXISTS idx_guide_volume ON guide_picks(volume_no);
"""

# FTS5 trigram tables keep their own text copy (synchronously maintained on
# commit) so substring search never full-scans the million-row moves table.
_FTS_SCHEMA = [
    "CREATE VIRTUAL TABLE IF NOT EXISTS games_fts USING fts5("
    "ref UNINDEXED, volume_no UNINDEXED, search_text, tokenize='trigram')",
    "CREATE VIRTUAL TABLE IF NOT EXISTS moves_fts USING fts5("
    "ref UNINDEXED, n UNINDEXED, text, tokenize='trigram')",
]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_text(value: str) -> str:
    return re.sub(r"[\s　]+", "", value or "")


def _like_escape(token: str) -> str:
    return token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass
class IngestResult:
    session_id: str
    commits: list[CommitReport] = field(default_factory=list)
    draft: dict[str, Any] | None = None
    route_hints: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "commits": [c.to_dict() for c in self.commits],
            "draft": self.draft,
            "route_hints": self.route_hints,
        }


class Library:
    """A persisted multi-volume library rooted at ``store_dir``."""

    def __init__(self, store_dir: str | os.PathLike[str], *, initialize: bool = True,
                 search_workers: int | None = None) -> None:
        self.root = Path(store_dir)
        self.volume_index_dir = self.root / "volume-index"
        self.games_dir = self.root / "games"
        self.draft_dir = self.root / "draft"
        self.db_path = self.root / "index.sqlite"
        self._write_lock = threading.RLock()
        if search_workers is None:
            try:
                search_workers = min(4, max(1, os.cpu_count() or 1))
            except NotImplementedError:
                search_workers = 1
        self.search_workers = max(1, int(search_workers))
        self._volume_title_cache: dict[int, str] | None = None
        if initialize:
            self.root.mkdir(parents=True, exist_ok=True)
            self.volume_index_dir.mkdir(parents=True, exist_ok=True)
            self.games_dir.mkdir(parents=True, exist_ok=True)
            self.draft_dir.mkdir(parents=True, exist_ok=True)
            self._init_db()
            with self._connect() as con:
                con.execute(
                    "INSERT OR IGNORE INTO meta(key,value) VALUES('format','qipu-store/1')"
                )

    # ------------------------------------------------------------- database
    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        return con

    def _init_db(self) -> None:
        with self._connect() as con:
            con.executescript(SCHEMA)
            self._migrate_columns(con)
            for stmt in _FTS_SCHEMA:
                con.execute(stmt)
            self._backfill_fts(con)

    def _migrate_columns(self, con: sqlite3.Connection) -> None:
        """Upgrade pre-guide stores in place without touching committed bytes."""
        cols = {r["name"] for r in con.execute("PRAGMA table_info(games)")}
        if "closed" not in cols:
            con.execute("ALTER TABLE games ADD COLUMN closed INTEGER NOT NULL DEFAULT 1")
            con.execute("CREATE INDEX IF NOT EXISTS idx_games_closed ON games(closed)")

    def _backfill_fts(self, con: sqlite3.Connection) -> None:
        """Populate FTS tables once for stores created before they existed."""
        if con.execute("SELECT COUNT(*) FROM games_fts").fetchone()[0] == 0:
            con.execute(
                "INSERT INTO games_fts(ref, volume_no, search_text) "
                "SELECT ref, volume_no, search_text FROM games"
            )
        if con.execute("SELECT COUNT(*) FROM moves_fts").fetchone()[0] == 0:
            con.execute(
                "INSERT INTO moves_fts(ref, n, text) SELECT ref, n, text FROM moves"
            )

    # ------------------------------------------------------------- ingestion
    def ingest_bytes(self, data: bytes, *, source: str = "memory", session_id: str | None = None) -> IngestResult:
        session = self.open_session(session_id=session_id, source=source)
        session.feed(data)
        session.finish()
        return session.result()

    def ingest_file(self, path: str | os.PathLike[str], *, chunk_size: int = 1 << 20,
                    session_id: str | None = None) -> IngestResult:
        path = Path(path)
        session = self.open_session(session_id=session_id, source=f"file:{path.name}")
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                session.feed(chunk)
        session.finish()
        return session.result()

    def open_session(self, session_id: str | None = None, *, source: str = "stream") -> "IngestSession":
        return IngestSession(self, session_id=session_id or uuid.uuid4().hex[:12], source=source)

    def commit_volume(self, vol: VolumeRecord, *, source: str = "stream") -> CommitReport:
        """Atomically publish one sealed volume into the committed zone.

        Idempotent for identical digests; refuses to overwrite a volume number
        that already exists with different content.
        """
        if not vol.sealed or vol.boundary is None:
            raise DraftIsolationError(
                f"volume v={vol.v} is not sealed by a verified boundary; it stays in draft"
            )
        digest = vol.boundary.digest
        index_name = vol.index_file
        index_path = self.volume_index_dir / index_name
        refs = [game.ref for game in vol.games]
        self._volume_title_cache = None  # force refresh on next search

        with self._write_lock, self._connect() as con:
            row = con.execute("SELECT segment_sha, index_file FROM volumes WHERE volume_no=?", (vol.v,)).fetchone()
            if row is not None:
                if row["segment_sha"] == digest:
                    return CommitReport(
                        volume_no=vol.v,
                        index_path=str(index_path),
                        created=False,
                        refs=refs,
                        segment_sha=digest,
                        reason="idempotent-replay",
                    )
                raise VolumeConflict(
                    f"volume {vol.v} already committed with digest {row['segment_sha'][:12]}; "
                    f"refusing to replace it with {digest[:12]} (stable references)"
                )

            # 1) immutable per-game citable bodies
            for game in vol.games:
                body_path = self.games_dir / f"{game.ref}.json"
                payload = game.to_dict()
                game.content_sha = _canonical_sha(payload)
                payload["content_sha"] = game.content_sha
                _atomic_write_json(body_path, payload, indent=None)

            # 2) exactly one per-volume index document
            index_doc = vol.to_index_dict()
            index_doc["store_format"] = "qipu-volume-index/1"
            _atomic_write_json(index_path, index_doc)

            # 3) relational query index in one transaction
            con.execute(
                "INSERT INTO volumes(volume_no,title,page0,page1,segment_sha,segment_bytes,"
                "boundary_seq,index_file,source,committed_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    vol.v, vol.title, vol.page0, vol.page1, digest, vol.boundary.length,
                    vol.boundary.seq, index_name, source, utc_now(),
                ),
            )
            for game in vol.games:
                search_text = "\n".join(
                    [vol.title, game.red, game.black, game.result, game.date, game.event,
                     " ".join(m.text for m in game.moves), "\n".join(game.comments)]
                )
                con.execute(
                    "INSERT INTO games(ref,volume_no,g,page,red,black,result,date,event,move_count,"
                    "first_move_offset,start_offset,end_offset,body_file,content_sha,closed,search_text) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        game.ref, vol.v, game.g, game.page, game.red, game.black, game.result,
                        game.date, game.event, game.move_count, game.first_move_offset,
                        game.start_offset, game.end_offset, f"games/{game.ref}.json",
                        game.content_sha, 1 if game.closed else 0, search_text,
                    ),
                )
                con.executemany(
                    "INSERT INTO moves(ref,n,text,coord,offset) VALUES(?,?,?,?,?)",
                    [(game.ref, m.n, m.text, m.coord, m.offset) for m in game.moves],
                )
                con.execute(
                    "INSERT INTO games_fts(ref, volume_no, search_text) VALUES(?,?,?)",
                    (game.ref, vol.v, search_text),
                )
                con.executemany(
                    "INSERT INTO moves_fts(ref, n, text) VALUES(?,?,?)",
                    [(game.ref, m.n, m.text) for m in game.moves],
                )
            con.commit()

        return CommitReport(
            volume_no=vol.v,
            index_path=str(index_path),
            created=True,
            refs=refs,
            segment_sha=digest,
            reason="committed",
        )

    # ------------------------------------------------------------- reads
    def list_volumes(self) -> list[dict[str, Any]]:
        with self._connect() as con:
            rows = con.execute(
                "SELECT v.*, (SELECT COUNT(*) FROM games g WHERE g.volume_no=v.volume_no) AS game_count "
                "FROM volumes v ORDER BY v.volume_no"
            ).fetchall()
        return [dict(r) for r in rows]

    def volume_index_path(self, volume_no: int) -> Path:
        return self.volume_index_dir / f"vol-{int(volume_no):04d}.index.json"

    def get_volume_index(self, volume_no: int) -> dict[str, Any]:
        path = self.volume_index_path(volume_no)
        if not path.exists():
            raise UnknownRef(f"no committed volume index for v={volume_no}")
        return json.loads(path.read_text(encoding="utf-8"))

    def all_refs(self) -> dict[str, str]:
        with self._connect() as con:
            rows = con.execute("SELECT ref, content_sha FROM games ORDER BY ref").fetchall()
        return {r["ref"]: r["content_sha"] for r in rows}

    def ref_exists(self, ref: str) -> bool:
        try:
            parse_ref(ref)
        except ValueError:
            return False
        return (self.games_dir / f"{ref}.json").exists()

    def open_game(self, ref: str) -> GameRecord:
        parse_ref(ref)  # validate paper-coordinate shape
        path = self.games_dir / f"{ref}.json"
        if not path.exists():
            raise UnknownRef(f"citable body missing for {ref}")
        data = json.loads(path.read_text(encoding="utf-8"))
        moves = [Move(n=m["n"], text=m["text"], offset=m["offset"], coord=m.get("coord")) for m in data["moves"]]
        return GameRecord(
            volume_no=data["volume_no"],
            g=data["g"],
            page=data.get("page"),
            red=data.get("red", ""),
            black=data.get("black", ""),
            result=data.get("result", ""),
            date=data.get("date", ""),
            event=data.get("event", ""),
            moves=moves,
            comments=list(data.get("comments", [])),
            start_offset=data.get("start_offset", -1),
            end_offset=data.get("end_offset", -1),
            closed=bool(data.get("closed", True)),
            closed_order=data.get("closed_order"),
            content_sha=data.get("content_sha"),
        )

    def game_summary(self, ref: str) -> dict[str, Any]:
        with self._connect() as con:
            row = con.execute(
                "SELECT g.*, v.title AS volume_title FROM games g JOIN volumes v ON v.volume_no=g.volume_no "
                "WHERE g.ref=?",
                (ref,),
            ).fetchone()
        if row is None:
            raise UnknownRef(f"unknown ref {ref}")
        return dict(row)

    def resolve_click(self, ref: str, move_no: int | None = None) -> ClickTarget:
        game = self.open_game(ref)
        if move_no is None:
            move_no = 1
        move = next((m for m in game.moves if m.n == move_no), None)
        if move is None:
            raise UnknownRef(f"{ref} has no move #{move_no} (actual move count {game.move_count})")
        summary = self.game_summary(ref)
        return ClickTarget(
            ref=ref,
            volume_no=game.volume_no,
            volume_title=summary["volume_title"],
            paper_page=game.page,
            game_no=game.g,
            move_no=move.n,
            move_text=move.text,
            coord=move.coord,
            offset=move.offset,
            red=game.red,
            black=game.black,
            result=game.result,
        )

    def search(self, query: str, *, limit: int = 50, workers: int | None = None) -> list[SearchHit]:
        """Paper-coordinate search over *closed* games only.

        Substring matching uses the FTS5 trigram index (LIKE fallback for
        sub-trigram tokens).  All token ANDs and the page LIMIT are pushed into
        SQL so Python never materializes the full (multi-million row) match set;
        large stores fan the query out across ``workers`` connections by volume.
        """
        q = (query or "").strip()
        if not q:
            return []
        raw_tokens = [t for t in re.split(r"\s+", q) if t]
        tokens = [normalize_text(t) for t in raw_tokens] or [normalize_text(q)]
        workers = self.search_workers if workers is None else max(1, int(workers))
        if workers <= 1:
            return self._search_shard(tokens, limit, None, None)
        volume_count = len(self.list_volumes())
        shards = min(workers, max(1, volume_count))
        if shards <= 1:
            return self._search_shard(tokens, limit, None, None)

        def run(shard: int) -> list[SearchHit]:
            con = self._connect()
            try:
                return self._search_shard(tokens, limit, shard, shards, con=con)
            finally:
                con.close()

        with ThreadPoolExecutor(max_workers=shards) as pool:
            parts = list(pool.map(run, range(shards)))
        merged: dict[tuple[str, int, str], SearchHit] = {}
        for part in parts:
            for hit in part:
                merged.setdefault((hit.ref, hit.move_no, hit.kind), hit)
        ordered = sorted(
            merged.values(),
            key=lambda h: (h.volume_no, h.game_no, h.move_no, 0 if h.kind == "move" else 1, -h.score),
        )
        return ordered[:limit]

    def _title_cache(self, con: sqlite3.Connection) -> dict[int, str]:
        # Volume titles are immutable once committed; cache at library level.
        if self._volume_title_cache is None:
            self._volume_title_cache = {
                r["volume_no"]: r["title"]
                for r in con.execute("SELECT volume_no, title FROM volumes")
            }
        return self._volume_title_cache

    def _search_shard(
        self,
        tokens: list[str],
        limit: int,
        shard: int | None,
        shard_count: int | None,
        *,
        con: sqlite3.Connection | None = None,
    ) -> list[SearchHit]:
        own_con = con is None
        con = con or self._connect()
        try:
            titles = self._title_cache(con)
            shard_clause = ""
            shard_args: tuple[Any, ...] = ()
            if shard_count and shard is not None:
                shard_clause = " AND g.volume_no % ? = ?"
                shard_args = (shard_count, shard)
            hits: dict[tuple[str, int, str], SearchHit] = {}

            # Move-level anchors: every token must occur in the move text.
            move_rows = self._fts_move_rows(con, tokens, shard_clause, shard_args, limit)
            for r in move_rows:
                text = r["text"]
                norm = normalize_text(text)
                if norm == tokens[0]:
                    score = 100
                elif norm.startswith(tokens[0]):
                    score = 80
                else:
                    score = 60
                hits[(r["ref"], r["n"], "move")] = SearchHit(
                    kind="move", ref=r["ref"], volume_no=r["volume_no"],
                    volume_title=titles.get(r["volume_no"], f"卷{r['volume_no']}"),
                    page=r["page"], game_no=r["game_no"], red=r["red"], black=r["black"],
                    move_no=r["n"], move_text=text, offset=r["offset"],
                    snippet=f"第{r['n']}手 {text}", score=score,
                )

            # Game / commentary / player-name matches (anchor at first move).
            for r in self._fts_game_rows(con, tokens, shard_clause, shard_args, limit):
                key = (r["ref"], 1, "game")
                if key in hits:
                    continue
                snippet, field_name = _snippet_for(r["search_text"], tokens[0], r)
                hits[key] = SearchHit(
                    kind="game", ref=r["ref"], volume_no=r["volume_no"],
                    volume_title=r["volume_title"], page=r["page"], game_no=r["g"],
                    red=r["red"], black=r["black"], move_no=1,
                    move_text="", snippet=f"{field_name}: {snippet}", score=40,
                )

            ordered = sorted(
                hits.values(),
                key=lambda h: (h.volume_no, h.game_no, h.move_no, 0 if h.kind == "move" else 1, -h.score),
            )
            return ordered[:limit]
        finally:
            if own_con:
                con.close()

    @staticmethod
    def _fts_match(token: str) -> str:
        # FTS5 string literal: wrap in double quotes and double embedded quotes.
        return '"' + token.replace('"', '""') + '"'

    def _fts_where(self, fts_table: str, outer: str, tokens: list[str]) -> tuple[str, list[Any]]:
        """AND-combined FTS MATCH, or per-token LIKE for sub-trigram tokens."""
        long_tokens = [t for t in tokens if len(t) >= 3]
        short_tokens = [t for t in tokens if len(t) < 3]
        clauses: list[str] = []
        args: list[Any] = []
        if long_tokens:
            match_expr = " AND ".join(self._fts_match(t) for t in long_tokens)
            clauses.append(
                f"{outer}.rowid IN (SELECT rowid FROM {fts_table} WHERE {fts_table} MATCH ?)"
            )
            args.append(match_expr)
        for tok in short_tokens:
            if fts_table == "moves_fts":
                clauses.append("m.text LIKE ? ESCAPE '\\'")
            else:
                clauses.append("g.search_text LIKE ? ESCAPE '\\'")
            args.append(f"%{_like_escape(tok)}%")
        return (" AND " + " AND ".join(clauses)) if clauses else "", args

    def _fts_move_rows(
        self,
        con: sqlite3.Connection,
        tokens: list[str],
        shard_clause: str,
        shard_args: tuple[Any, ...],
        limit: int,
    ) -> list[sqlite3.Row]:
        fts_where, fts_args = self._fts_where("moves_fts", "m", tokens)
        sql = (
            "SELECT m.ref AS ref, m.n AS n, m.text AS text, m.coord AS coord, m.offset AS offset, "
            "g.volume_no AS volume_no, g.page AS page, g.g AS game_no, g.red AS red, g.black AS black "
            "FROM moves m JOIN games g ON g.ref=m.ref WHERE g.closed=1"
            + shard_clause + fts_where
            + " ORDER BY g.volume_no, g.g, m.n LIMIT ?"
        )
        return con.execute(sql, (*shard_args, *fts_args, limit)).fetchall()

    def _fts_game_rows(
        self,
        con: sqlite3.Connection,
        tokens: list[str],
        shard_clause: str,
        shard_args: tuple[Any, ...],
        limit: int,
    ) -> list[sqlite3.Row]:
        fts_where, fts_args = self._fts_where("games_fts", "g", tokens)
        sql = (
            "SELECT g.*, v.title AS volume_title FROM games g JOIN volumes v ON v.volume_no=g.volume_no "
            "WHERE g.closed=1" + shard_clause + fts_where
            + " ORDER BY g.volume_no, g.g LIMIT ?"
        )
        return con.execute(sql, (*shard_args, *fts_args, limit)).fetchall()

    def compare_openings(self, ref_a: str, ref_b: str) -> dict[str, Any]:
        """Aligned move-by-move comparison of two committed games."""
        a = self.open_game(ref_a)
        b = self.open_game(ref_b)
        pairs: list[dict[str, Any]] = []
        common = 0
        for ma, mb in zip(a.moves, b.moves):
            same = ma.text == mb.text
            if same:
                common += 1
            pairs.append({
                "move_no": ma.n,
                "a": {"text": ma.text, "coord": ma.coord, "offset": ma.offset},
                "b": {"text": mb.text, "coord": mb.coord, "offset": mb.offset},
                "same": same,
            })
            if not same:
                break
        return {
            "a": {"ref": a.ref, "paper": _paper(a), "move_count": a.move_count},
            "b": {"ref": b.ref, "paper": _paper(b), "move_count": b.move_count},
            "common_opening_moves": common,
            "pairs": pairs,
        }

    # ------------------------------------------------------------- pins
    def create_pin(self, source_key: str, target_ref: str, target_move: int = 1, note: str = "") -> dict[str, Any]:
        if not self.ref_exists(target_ref):
            raise UnknownRef(f"pin target must be a committed citable ref, got {target_ref!r}")
        if not source_key.startswith("draft:") and not self.ref_exists(source_key):
            raise UnknownRef(f"pin source is neither a committed ref nor a draft key: {source_key!r}")
        pin_id = "pin-" + uuid.uuid4().hex[:10]
        with self._write_lock, self._connect() as con:
            con.execute(
                "INSERT INTO pins(pin_id,source_key,target_ref,target_move,note,created_at) VALUES(?,?,?,?,?,?)",
                (pin_id, source_key, target_ref, target_move, note, utc_now()),
            )
            con.commit()
        return self.get_pin(pin_id)

    def get_pin(self, pin_id: str) -> dict[str, Any]:
        with self._connect() as con:
            row = con.execute("SELECT * FROM pins WHERE pin_id=?", (pin_id,)).fetchone()
        if row is None:
            raise UnknownRef(f"unknown pin {pin_id}")
        return dict(row)

    def list_pins(self) -> list[dict[str, Any]]:
        with self._connect() as con:
            rows = con.execute("SELECT * FROM pins ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    def resolve_pin(self, pin_id: str) -> dict[str, Any]:
        pin = self.get_pin(pin_id)
        target = self.resolve_click(pin["target_ref"], pin["target_move"])
        source: dict[str, Any]
        if pin["source_key"].startswith("draft:"):
            source = {"kind": "draft", "key": pin["source_key"], "preview": self._draft_preview_for_key(pin["source_key"])}
        else:
            game = self.open_game(pin["source_key"])
            source = {"kind": "committed", "game": game.to_dict(), "paper": _paper(game)}
        return {"pin": pin, "source": source, "target": target.to_dict()}

    # ------------------------------------------------------------- drafts
    def draft_session_dir(self, session_id: str) -> Path:
        return self.draft_dir / session_id

    def write_draft_preview(self, session_id: str, snapshot: ParseSnapshot, hints: Iterable[dict[str, Any]]) -> Path:
        d = self.draft_session_dir(session_id)
        d.mkdir(parents=True, exist_ok=True)
        path = d / "preview.json"
        _atomic_write_json(path, {"session_id": session_id, "updated_at": utc_now(),
                                  "snapshot": snapshot.to_dict(), "route_hints": list(hints)})
        return path

    def append_route_hint(self, session_id: str, hint: dict[str, Any]) -> None:
        d = self.draft_session_dir(session_id)
        d.mkdir(parents=True, exist_ok=True)
        with (d / "hints.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(hint, ensure_ascii=False) + "\n")

    def latest_draft(self) -> dict[str, Any] | None:
        previews = list(self.draft_dir.glob("*/preview.json"))
        if not previews:
            return None
        newest = max(previews, key=lambda p: p.stat().st_mtime)
        return json.loads(newest.read_text(encoding="utf-8"))

    def _draft_preview_for_key(self, key: str) -> dict[str, Any] | None:
        parts = key.split(":")
        if len(parts) < 4 or parts[0] != "draft":
            return None
        sid = parts[1]
        path = self.draft_session_dir(sid) / "preview.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))


class IngestSession:
    """A single authoritative byte route plus a quarantined secondary route."""

    def __init__(self, library: Library, session_id: str, *, source: str) -> None:
        self.library = library
        self.session_id = session_id
        self.source = source
        self.parser = IncrementalParser()
        self.route_hints: list[dict[str, Any]] = []
        self.commits: list[CommitReport] = []
        self._processed_boundaries: set[tuple[int, int]] = set()
        self.dir = library.draft_session_dir(session_id)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._write_preview()

    def feed(self, data: bytes | bytearray) -> list[Any]:
        events = self.parser.feed(data)
        self._drain_boundaries()
        self._write_preview()
        return events

    def push_route_event(self, kind: str, **fields: Any) -> dict[str, Any]:
        """Deliver an event from a *different route* (metadata/parallel feed).

        Such events are recorded in the draft quarantine only.  They never move
        parser volume context and never create citable refs.
        """
        hint = {"at": utc_now(), "route": "secondary", "kind": kind, **fields}
        self.route_hints.append(hint)
        self.library.append_route_hint(self.session_id, hint)
        self._write_preview()
        return hint

    def preview(self) -> ParseSnapshot:
        return self.parser.preview()

    def finish(self) -> IngestResult:
        self.parser.finish()
        self._drain_boundaries()
        self._write_preview(final=True)
        return self.result()

    def result(self) -> IngestResult:
        return IngestResult(
            session_id=self.session_id,
            commits=list(self.commits),
            draft=self.parser.preview().to_dict(),
            route_hints=list(self.route_hints),
        )

    # ------------------------------------------------------------- internals
    def _drain_boundaries(self) -> None:
        """Commit every boundary frame not yet processed in this session.

        A retransmitted frame lands at a new byte offset with the same digest;
        the library answers with an idempotent replay report.
        """
        for vol in self.parser.volumes:
            boundary = vol.boundary
            if boundary is None:
                continue
            key = (vol.v, boundary.start_offset)
            if key in self._processed_boundaries:
                continue
            self._processed_boundaries.add(key)
            report = self.library.commit_volume(vol, source=f"session:{self.session_id}:{self.source}")
            self.commits.append(report)

    def _write_preview(self, *, final: bool = False) -> None:
        snapshot = self.parser.preview()
        snap_dict = snapshot.to_dict()
        closed = snap_dict.get("closed_games") or []
        # The draft artifact is a live preview, not the committed index: keep
        # only the most recent closures plus the total to avoid O(n^2) writes
        # on long-running tail sessions.
        snap_dict["closed_total"] = len(closed)
        snap_dict["closed_games"] = closed[-100:]
        payload = {
            "session_id": self.session_id,
            "source": self.source,
            "updated_at": utc_now(),
            "final": final,
            "snapshot": snap_dict,
            "route_hints": list(self.route_hints),
            "commits": [c.to_dict() for c in self.commits],
        }
        _atomic_write_json(self.dir / "preview.json", payload)


# ------------------------------------------------------------------ helpers
def _paper(game: GameRecord) -> dict[str, Any]:
    return {"volume_no": game.volume_no, "paper_page": game.page, "game_no": game.g}


def _canonical_sha(payload: dict[str, Any]) -> str:
    import hashlib

    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _atomic_write_json(path: Path, payload: dict[str, Any], *, indent: int | None = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=indent), encoding="utf-8")
    os.replace(tmp, path)


def _snippet_for(search_text: str, token: str, row: sqlite3.Row) -> tuple[str, str]:
    idx = search_text.find(token)
    if idx == -1:
        norm_text = normalize_text(search_text)
        norm_tok = normalize_text(token)
        idx = norm_text.find(norm_tok)
        if idx == -1:
            return search_text[:80], "正文"
        return norm_text[max(0, idx - 20): idx + len(norm_tok) + 40], "正文"
    start = max(0, idx - 24)
    end = min(len(search_text), idx + len(token) + 48)
    snippet = search_text[start:end].replace("\n", " / ")
    for name, value in (("红方", row["red"]), ("黑方", row["black"]), ("赛事", row["event"]),
                        ("结果", row["result"])):
        if value and token in normalize_text(value):
            return snippet, name
    return snippet, "棋评/着法"
