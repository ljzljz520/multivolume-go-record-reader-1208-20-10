"""名局导读助手 (famous-game guide).

The guide works strictly on top of the committed store and never invents a
reference of its own:

* :class:`~qipu.model.CoachProfile` carries the coach's 布局 (opening keywords,
  AND-combined) and 难度 (move-count band).
* Recommendations are *closed* games only.  A game whose stream never carried
  an ``@QV/ENDGAME`` stays unfinished, is marked ``closed=0`` and can never be
  recommended or published into the guide.
* The same game reprinted in another volume has an identical *body fingerprint*
  (players + move texts + comments, deliberately excluding paper coordinate and
  ref).  Only the first-seen printing is selected; later printings are recorded
  in ``reprint_refs`` and never re-selected.
* Editors must click back through every key move (resolved through the normal
  paper-coordinate click path) before a pick can be approved into the catalog.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable

from .errors import DraftIsolationError, UnknownRef
from .model import (
    DIFFICULTY_BANDS,
    CoachProfile,
    GameRecord,
    GuidePick,
    PICK_APPROVED,
    PICK_RECOMMENDED,
    PICK_REJECTED,
    PICK_REVIEWED,
    parse_ref,
)
from .parser import IncrementalParser
from .store import Library, _atomic_write_json, utc_now


def body_fingerprint(game: GameRecord) -> str:
    """Content identity shared by every printing of the same game.

    Paper coordinate (volume/game number/page) and offsets are deliberately
    excluded so a same-game reprint in another volume hashes identically.
    """
    payload = {
        "red": game.red,
        "black": game.black,
        "result": game.result,
        "moves": [m.text for m in game.moves],
        "comments": list(game.comments),
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def classify_difficulty(move_count: int) -> str:
    for name, (lo, hi) in DIFFICULTY_BANDS.items():
        if lo <= move_count <= hi:
            return name
    return "名局"


def key_moves_for(game: GameRecord) -> list[int]:
    """Editor review anchors: opening key, mid-game pivot and closing move."""
    n = game.move_count
    if n <= 0:
        return []
    anchors = {1, max(1, (n + 1) // 2), n}
    return sorted(anchors)


class GuideError(ValueError):
    """A guide workflow rule was violated."""


class GuideStore:
    """Persisted recommendation/review/approval workflow for one library."""

    def __init__(self, library: Library) -> None:
        self.library = library
        self.guide_dir = library.root / "guide"
        self.catalog_path = self.guide_dir / "catalog.json"
        self._lock = threading.RLock()
        self.guide_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------- queries
    def _connect(self) -> sqlite3.Connection:
        return self.library._connect()

    def list_picks(self, status: str | None = None) -> list[GuidePick]:
        sql = "SELECT * FROM guide_picks"
        args: tuple[Any, ...] = ()
        if status:
            sql += " WHERE status=?"
            args = (status,)
        sql += " ORDER BY volume_no, game_no"
        with self._connect() as con:
            rows = con.execute(sql, args).fetchall()
        return [_pick_from_row(r) for r in rows]

    def get_pick(self, pick_id: str) -> GuidePick:
        with self._connect() as con:
            row = con.execute("SELECT * FROM guide_picks WHERE pick_id=?", (pick_id,)).fetchone()
        if row is None:
            raise UnknownRef(f"unknown guide pick {pick_id}")
        return _pick_from_row(row)

    def get_pick_by_ref(self, ref: str) -> GuidePick:
        with self._connect() as con:
            row = con.execute("SELECT * FROM guide_picks WHERE ref=?", (ref,)).fetchone()
        if row is None:
            raise UnknownRef(f"no guide pick for ref {ref}")
        return _pick_from_row(row)

    def fingerprint_owner(self, fingerprint: str) -> GuidePick | None:
        with self._connect() as con:
            row = con.execute(
                "SELECT * FROM guide_picks WHERE fingerprint=? ORDER BY volume_no, game_no LIMIT 1",
                (fingerprint,),
            ).fetchone()
        return _pick_from_row(row) if row else None

    # ------------------------------------------------------------- recommendation
    def recommend(self, profile: CoachProfile) -> list[GuidePick]:
        """Apply the coach profile over closed games; dedupe reprints.

        Only freshly created picks are returned; already-known fingerprints are
        either the canonical pick (kept) or a reprint (recorded, never selected).
        """
        created: list[GuidePick] = []
        with self._lock, self._connect() as con:
            # Pass 1: whole-library fingerprint map in paper order so a reprint
            # is recognized even when its canonical game is outside the profile
            # or the limit window.
            ordered = con.execute(
                "SELECT ref FROM games WHERE closed=1 ORDER BY volume_no, g"
            ).fetchall()
            fp_owner: dict[str, str] = {}           # fingerprint -> canonical ref
            reprints_of: dict[str, list[str]] = {}  # canonical ref -> later printings
            all_reprints: set[str] = set()
            for r in ordered:
                ref = r["ref"]
                fp = body_fingerprint(self.library.open_game(ref))
                owner = fp_owner.get(fp)
                if owner is None:
                    fp_owner[fp] = ref
                else:
                    reprints_of.setdefault(owner, []).append(ref)
                    all_reprints.add(ref)

            # Persist reprint links onto whichever pick already owns the body.
            for owner_ref, extra in reprints_of.items():
                owner_row = con.execute(
                    "SELECT * FROM guide_picks WHERE ref=?", (owner_ref,)
                ).fetchone()
                if owner_row is not None:
                    owner = _pick_from_row(owner_row)
                    merged = sorted(set(owner.reprint_refs) | set(extra))
                    if merged != owner.reprint_refs:
                        con.execute(
                            "UPDATE guide_picks SET reprint_refs=?, updated_at=? WHERE pick_id=?",
                            (json.dumps(merged, ensure_ascii=False), utc_now(), owner.pick_id),
                        )

            # Pass 2: create picks only for profile-matching canonical games.
            for row in self._candidate_rows(con, profile):
                ref = row["ref"]
                if ref in all_reprints:
                    continue  # reprint: never selected
                if con.execute("SELECT 1 FROM guide_picks WHERE ref=?", (ref,)).fetchone():
                    continue
                game = self.library.open_game(ref)
                if not game.closed:  # defensive: unfinished games never enter the guide
                    continue
                fingerprint = body_fingerprint(game)
                now = utc_now()
                pick = GuidePick(
                    pick_id="pick-" + uuid.uuid4().hex[:12],
                    ref=ref,
                    fingerprint=fingerprint,
                    volume_no=game.volume_no,
                    game_no=game.g,
                    paper_page=game.page,
                    red=game.red,
                    black=game.black,
                    result=game.result,
                    move_count=game.move_count,
                    difficulty=classify_difficulty(game.move_count),
                    opening_keywords=list(profile.opening_keywords),
                    key_moves=key_moves_for(game),
                    reprint_refs=reprints_of.get(ref, []),
                    status=PICK_RECOMMENDED,
                    reviewed_moves=[],
                    coach=profile.name,
                    created_at=now,
                    updated_at=now,
                )
                _insert_pick(con, pick)
                created.append(pick)
            con.commit()
        return created

    def _candidate_rows(self, con: sqlite3.Connection, profile: CoachProfile) -> list[sqlite3.Row]:
        sql = "SELECT g.*, v.title AS volume_title FROM games g JOIN volumes v ON v.volume_no=g.volume_no "
        sql += "WHERE g.closed=1"
        args: list[Any] = []
        if profile.min_moves is not None:
            sql += " AND g.move_count >= ?"
            args.append(profile.min_moves)
        if profile.max_moves is not None:
            sql += " AND g.move_count <= ?"
            args.append(profile.max_moves)
        for tok in profile.opening_keywords:
            if len(tok) >= 3:
                sql += (" AND g.rowid IN (SELECT rowid FROM games_fts WHERE games_fts MATCH ?)")
                args.append(Library._fts_match(tok))
            else:
                sql += " AND g.search_text LIKE ? ESCAPE '\\'"
                args.append(f"%{tok}%")
        sql += " ORDER BY g.volume_no, g.g LIMIT ?"
        args.append(max(1, profile.limit) * 4)  # room for reprint filtering
        return con.execute(sql, args).fetchall()

    # ------------------------------------------------------------- editor workflow
    def record_click_review(self, pick_id: str, move_no: int) -> GuidePick:
        """Mark one key move as reviewed, resolving it through the click path."""
        with self._lock:
            pick = self.get_pick(pick_id)
            if pick.status == PICK_APPROVED:
                return pick
            if move_no not in pick.key_moves:
                raise GuideError(f"move {move_no} is not a key move of {pick.ref}: {pick.key_moves}")
            # The click path itself must resolve, proving the paper anchor exists.
            self.library.resolve_click(pick.ref, move_no)
            reviewed = set(pick.reviewed_moves)
            reviewed.add(move_no)
            pick.reviewed_moves = sorted(reviewed)
            if set(pick.reviewed_moves) >= set(pick.key_moves) and pick.status == PICK_RECOMMENDED:
                pick.status = PICK_REVIEWED
            pick.updated_at = utc_now()
            self._persist(pick)
            return pick

    def approve(self, pick_id: str) -> GuidePick:
        """Approve into the catalog; requires every key move to be reviewed."""
        with self._lock:
            pick = self.get_pick(pick_id)
            missing = sorted(set(pick.key_moves) - set(pick.reviewed_moves))
            if missing:
                raise DraftIsolationError(
                    f"cannot approve {pick.ref}: key moves not yet reviewed: {missing}"
                )
            if pick.status == PICK_REJECTED:
                raise GuideError(f"{pick.ref} was rejected; re-open it before approving")
            pick.status = PICK_APPROVED
            pick.updated_at = utc_now()
            self._persist(pick)
            self._write_catalog()
            return pick

    def reject(self, pick_id: str, note: str = "") -> GuidePick:
        with self._lock:
            pick = self.get_pick(pick_id)
            pick.status = PICK_REJECTED
            if note:
                pick.note = note
            pick.updated_at = utc_now()
            self._persist(pick)
            self._write_catalog()
            return pick

    def reset_to_recommended(self, pick_id: str) -> GuidePick:
        with self._lock:
            pick = self.get_pick(pick_id)
            pick.status = PICK_RECOMMENDED
            pick.reviewed_moves = []
            pick.updated_at = utc_now()
            self._persist(pick)
            self._write_catalog()
            return pick

    # ------------------------------------------------------------- catalog
    def catalog(self) -> dict[str, Any]:
        picks = [p for p in self.list_picks() if p.status == PICK_APPROVED]
        entries = [_catalog_entry(p, self.library) for p in picks]
        return {
            "format": "qipu-guide-catalog/1",
            "generated_at": utc_now(),
            "entry_count": len(entries),
            "volume_nos": sorted({p.volume_no for p in picks}),
            "entries": entries,
        }

    def _write_catalog(self) -> None:
        _atomic_write_json(self.catalog_path, self.catalog())

    def _persist(self, pick: GuidePick) -> None:
        with self._connect() as con:
            con.execute(
                "UPDATE guide_picks SET status=?, reviewed_moves=?, reprint_refs=?, note=?, updated_at=? "
                "WHERE pick_id=?",
                (
                    pick.status,
                    json.dumps(pick.reviewed_moves, ensure_ascii=False),
                    json.dumps(pick.reprint_refs, ensure_ascii=False),
                    pick.note,
                    pick.updated_at,
                    pick.pick_id,
                ),
            )
            con.commit()


# ------------------------------------------------------------- cut traversal
@dataclass
class CatalogRun:
    """Result of feeding a qipu stream through every 重号/终局 cut."""
    profile: CoachProfile
    whole_branch: list[str]
    cut_branches: list[list[str]] = field(default_factory=list)
    cuts_tested: int = 0
    invariant_ok: bool = True
    failures: list[dict[str, Any]] = field(default_factory=list)
    catalog: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile.to_dict(),
            "whole_branch": self.whole_branch,
            "cut_branches": self.cut_branches,
            "cuts_tested": self.cuts_tested,
            "invariant_ok": self.invariant_ok,
            "failures": self.failures,
            "catalog": self.catalog,
        }


def guide_cut_positions(data: bytes) -> list[int]:
    """All cut points inside duplicate game-number fields and ENDGAME markers.

    These are exactly the 断口 the brief names: every byte span of a ``g=``
    value (game numbers restart per volume, so the same numbers recur across
    volumes) and every byte of an ``@QV/ENDGAME`` line.
    """
    positions: set[int] = set()
    for marker in (b"\tg=", b"\t g="):
        start = 0
        while True:
            i = data.find(marker, start)
            if i == -1:
                break
            j = i + len(marker)
            while j < len(data) and 0x30 <= data[j] <= 0x39:
                j += 1
            positions.update(range(i, min(j + 1, len(data) + 1)))
            start = j
    tag = b"@QV/ENDGAME"
    start = 0
    while True:
        i = data.find(tag, start)
        if i == -1:
            break
        nl = data.find(b"\n", i)
        end = len(data) if nl == -1 else nl + 1
        positions.update(range(i, min(end + 1, len(data))))
        start = end
    return sorted(p for p in positions if 0 < p < len(data))


def _closed_game_branch(parser: IncrementalParser) -> list[str]:
    """Paper-coordinate branch of every closed game, in ENDGAME arrival order."""
    return [ref for _, _, ref in parser.closed_order]


def run_guide_catalog(
    library: Library,
    data: bytes,
    profile: CoachProfile,
    *,
    cuts: Iterable[int] | None = None,
) -> CatalogRun:
    """Ingest ``data`` whole and at every named cut, then build the guide.

    The committed volume numbers and the closed-game branch path produced by
    each cut feeding must match the whole-stream explanation exactly.  The
    guide catalog is then built once from the whole-run store.
    """
    whole_result = library.ingest_bytes(data, source="guide-whole")
    whole_parser = IncrementalParser()
    whole_parser.feed(data)
    whole_parser.finish()
    whole_branch = _closed_game_branch(whole_parser)
    whole_volumes = sorted(v.v for v in whole_parser.volumes if v.sealed)

    run = CatalogRun(profile=profile, whole_branch=whole_branch)
    cut_points = sorted(set(cuts)) if cuts is not None else guide_cut_positions(data)
    for cut in cut_points:
        run.cuts_tested += 1
        parser = IncrementalParser()
        parser.feed(data[:cut])
        parser.feed(data[cut:])
        parser.finish()
        branch = _closed_game_branch(parser)
        sealed = sorted(v.v for v in parser.volumes if v.sealed)
        run.cut_branches.append(branch)
        if branch != whole_branch or sealed != whole_volumes:
            run.invariant_ok = False
            run.failures.append({
                "cut": cut,
                "reason": "branch/volume differs from whole-stream",
                "branch": branch,
                "sealed_volumes": sealed,
            })

    guide = GuideStore(library)
    guide.recommend(profile)
    for pick in guide.list_picks(PICK_RECOMMENDED):
        for move_no in pick.key_moves:
            guide.record_click_review(pick.pick_id, move_no)
        guide.approve(pick.pick_id)
    run.catalog = guide.catalog()
    return run


# ------------------------------------------------------------------ helpers
def _insert_pick(con: sqlite3.Connection, pick: GuidePick) -> None:
    con.execute(
        "INSERT INTO guide_picks(pick_id,ref,fingerprint,volume_no,game_no,paper_page,red,black,"
        "result,move_count,difficulty,opening_keywords,key_moves,reprint_refs,status,reviewed_moves,"
        "coach,note,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            pick.pick_id, pick.ref, pick.fingerprint, pick.volume_no, pick.game_no, pick.paper_page,
            pick.red, pick.black, pick.result, pick.move_count, pick.difficulty,
            json.dumps(pick.opening_keywords, ensure_ascii=False),
            json.dumps(pick.key_moves, ensure_ascii=False),
            json.dumps(pick.reprint_refs, ensure_ascii=False),
            pick.status, json.dumps(pick.reviewed_moves, ensure_ascii=False),
            pick.coach, pick.note, pick.created_at, pick.updated_at,
        ),
    )


def _pick_from_row(row: sqlite3.Row) -> GuidePick:
    return GuidePick(
        pick_id=row["pick_id"],
        ref=row["ref"],
        fingerprint=row["fingerprint"],
        volume_no=row["volume_no"],
        game_no=row["game_no"],
        paper_page=row["paper_page"],
        red=row["red"],
        black=row["black"],
        result=row["result"],
        move_count=row["move_count"],
        difficulty=row["difficulty"],
        opening_keywords=json.loads(row["opening_keywords"] or "[]"),
        key_moves=json.loads(row["key_moves"] or "[]"),
        reprint_refs=json.loads(row["reprint_refs"] or "[]"),
        status=row["status"],
        reviewed_moves=json.loads(row["reviewed_moves"] or "[]"),
        coach=row["coach"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        note=row["note"],
    )


def _catalog_entry(pick: GuidePick, library: Library) -> dict[str, Any]:
    clicks = []
    for move_no in pick.key_moves:
        target = library.resolve_click(pick.ref, move_no)
        clicks.append(target.to_dict())
    return {
        "ref": pick.ref,
        "fingerprint": pick.fingerprint,
        "paper": {"volume_no": pick.volume_no, "paper_page": pick.paper_page, "game_no": pick.game_no},
        "red": pick.red,
        "black": pick.black,
        "result": pick.result,
        "move_count": pick.move_count,
        "difficulty": pick.difficulty,
        "opening_keywords": pick.opening_keywords,
        "key_moves": pick.key_moves,
        "key_move_clicks": clicks,
        "reprint_refs": pick.reprint_refs,
        "status": pick.status,
    }
