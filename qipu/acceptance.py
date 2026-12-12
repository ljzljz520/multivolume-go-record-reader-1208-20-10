"""End-to-end acceptance for the brief.

Run with::

    python3 -m qipu.acceptance [--root DIR] [--no-perf] [--keep]

It generates the described fixture groups inside a temp directory and asserts
every acceptance clause from the task statement.  Exit code 0 means all checks
passed; a non-zero exit code prints the first failure.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .fixtures import build_corpus_ten_volumes, build_special_pair, generate_bench_file
from .parser import IncrementalParser, canonical_signature, check_chunk_cuts, parse_all
from .store import Library
from .errors import UnknownRef


class AcceptanceFailure(AssertionError):
    pass


class Report:
    def __init__(self) -> None:
        self.checks: list[tuple[str, bool, str]] = []
        self.t0 = time.perf_counter()

    def check(self, name: str, condition: bool, detail: str = "") -> None:
        self.checks.append((name, bool(condition), detail))
        flag = "PASS" if condition else "FAIL"
        print(f"[{flag}] {name}" + (f" -- {detail}" if detail else ""), flush=True)
        if not condition:
            raise AcceptanceFailure(f"{name}: {detail}")

    def info(self, name: str, detail: str) -> None:
        self.checks.append((name, True, detail))
        print(f"[INFO] {name} -- {detail}", flush=True)

    def summary(self) -> int:
        passed = sum(1 for _, ok, _ in self.checks if ok)
        failed = len(self.checks) - passed
        elapsed = time.perf_counter() - self.t0
        print(f"\n=== acceptance: {passed} passed, {failed} failed, {elapsed:.1f}s ===")
        return 0 if failed == 0 else 1


def _move_offset(parser: IncrementalParser, ref: str, move_no: int) -> int:
    v, g = (int(ref[1:5]), int(ref[7:11]))
    vol = next(x for x in parser.volumes if x.v == v)
    game = next(x for x in vol.games if x.g == g)
    return next(m.offset for m in game.moves if m.n == move_no)


def run_acceptance(root: str | os.PathLike[str] | None = None, *, with_perf: bool = True,
                    keep: bool = False) -> int:
    report = Report()
    own_root = root is None
    work = Path(root) if root else Path(tempfile.mkdtemp(prefix="qipu-accept-"))
    work.mkdir(parents=True, exist_ok=True)
    print(f"acceptance workspace: {work}\n", flush=True)

    try:
        pair = build_special_pair()
        corpus = build_corpus_ten_volumes()
        (work / "special_pair.qipu").write_bytes(pair.combined)
        (work / "corpus10.qipu").write_bytes(corpus)
        report.info("fixtures", f"pair={len(pair.combined)} bytes, corpus10={len(corpus)} bytes")

        # ---------------------------------------------------------- 1. reference
        ref_pair = parse_all(pair.combined)
        report.check(
            "pair whole parse: exactly 2 sealed volumes / 6 games",
            [v.v for v in ref_pair.volumes] == [1, 2]
            and all(v.sealed for v in ref_pair.volumes)
            and [len(v.games) for v in ref_pair.volumes] == [4, 2],
            f"volumes={[(v.v, len(v.games), v.sealed) for v in ref_pair.volumes]}",
        )
        ref_corpus = parse_all(corpus)
        report.check(
            "corpus10 whole parse: exactly 10 sealed volumes x 5 games",
            len(ref_corpus.volumes) == 10 and all(v.sealed for v in ref_corpus.volumes)
            and all(len(v.games) == 5 for v in ref_corpus.volumes),
        )
        trap_vols = [v for v in ref_corpus.volumes]
        report.check(
            "separator wording inside commentary never opens extra volumes",
            len(trap_vols) == 10 and len(ref_corpus.closed_order) == 50,
            f"closed games={len(ref_corpus.closed_order)}",
        )

        # --------------------------------------------- 2. chunk-cut consistency
        cut_report = check_chunk_cuts(
            pair.combined, every_two_chunk=True, token_cuts=True, byte_by_byte=True
        )
        report.check(
            "pair invariant under every two-chunk cut + sensitive-token cuts + byte stream",
            cut_report.ok and cut_report.byte_by_byte_ok,
            f"tested={cut_report.tested} failures={cut_report.failures[:2]}",
        )
        corpus_cut = check_chunk_cuts(corpus, every_two_chunk=False, token_cuts=True, byte_by_byte=True)
        report.check(
            "corpus10 invariant under sensitive-token cuts and byte-by-byte feeding",
            corpus_cut.ok and corpus_cut.byte_by_byte_ok,
            f"tested={corpus_cut.tested} failures={corpus_cut.failures[:2]}",
        )
        for chunk_size in (1, 2, 3, 7, 16, 64, 4096):
            p = IncrementalParser()
            data = pair.combined
            for i in range(0, len(data), chunk_size):
                p.feed(data[i:i + chunk_size])
            p.finish()
            report.check(
                f"fixed chunk size {chunk_size} matches whole-file signature",
                canonical_signature(p) == canonical_signature(ref_pair),
            )

        # --------------------------------------------- 3. ten same-name volumes
        lib10 = Library(work / "lib10")
        ing10 = lib10.ingest_bytes(corpus, source="corpus10")
        report.check("corpus10 committed 10 volume indexes", len(ing10.commits) == 10
                     and all(c.created for c in ing10.commits),
                     f"commits={[(c.volume_no, c.created) for c in ing10.commits]}")
        index_files = sorted(p.name for p in lib10.volume_index_dir.glob("vol-*.index.json"))
        report.check("exactly ten per-volume index documents", len(index_files) == 10, str(index_files))

        name_hits = lib10.search("陈大同", limit=100)
        name_vols = sorted({h.volume_no for h in name_hits})
        report.check(
            "same opponent name 陈大同 is searchable in all ten volumes",
            name_vols == list(range(1, 11)),
            f"volumes={name_vols}, hits={len(name_hits)}",
        )
        lin_hits = lib10.search("林静", limit=100)
        lin_vols = sorted({h.volume_no for h in lin_hits})
        report.check("recurring pair 陈大同/林静 present in every volume", lin_vols == list(range(1, 11)),
                     f"volumes={lin_vols}")
        for v in range(1, 11):
            idx = lib10.get_volume_index(v)
            gnos = [g["game_no"] for g in idx["games"]]
            report.check(f"volume {v} game numbers restart at 1 and stay ordered", gnos == list(range(1, len(gnos) + 1)),
                         str(gnos))
        sep_hits = lib10.search("QVB", limit=20)
        report.check("separator text in commentary is indexed as body text, not a boundary",
                     len(lib10.list_volumes()) == 10 and len(sep_hits) > 0,
                     f"QVB hits={len(sep_hits)}")

        # ----------------------------- 4. special adjacent pair: live pause
        libpair = Library(work / "libpair")
        session = libpair.open_session(session_id="pair-live")
        pause_prefix = pair.combined[: pair.cut_before_boundary1]
        session.feed(pause_prefix)
        snap = session.preview()
        expected_closed = [f"v0001-g{g:04d}" for g in range(1, 5)]
        report.check(
            "at cut before volume-1 boundary: only volume 1 is genuinely open",
            snap.open_volume_nos == [1],
            f"open={snap.open_volume_nos}",
        )
        report.check(
            "closed-game order at pause matches whole-volume reference",
            [c["ref"] for c in snap.closed_games] == expected_closed
            and [c["closed_order"] for c in snap.closed_games] == [1, 2, 3, 4],
            str([(c["ref"], c["move_count"], c["first_move_offset"]) for c in snap.closed_games]),
        )
        ref_g4 = next(g for v in ref_pair.volumes if v.v == 1 for g in v.games if g.g == 4)
        snap_g4 = snap.closed_games[-1]
        report.check(
            "first-move offset of volume-1 last game is chunk-independent",
            snap_g4["first_move_offset"] == ref_g4.first_move_offset
            and snap_g4["move_count"] == ref_g4.move_count == 11,
            f"snap={snap_g4['first_move_offset']} ref={ref_g4.first_move_offset} "
            f"moves={ref_g4.move_count}",
        )
        report.check("nothing from the pair is committed before the boundary verifies",
                     libpair.list_volumes() == [])

        # Half-received volume-2 header must be preview-only.
        v2_tag = b"@QV/VOL\t"
        v2_header_start = pair.combined.index(v2_tag, pair.cut_before_boundary1 + len(pair.boundary1))
        half_cut = v2_header_start + len(b"@QV/VOL\tv=2\tpage0=29\tp")
        half_parser = IncrementalParser()
        half_parser.feed(pair.combined[:half_cut])
        half_snap = half_parser.preview()
        report.check(
            "half volume-2 header yields only a preview hint and no v2 model",
            half_snap.partial_volume_header is not None
            and half_snap.partial_volume_header.get("volume_no") == 2
            and all(v.v != 2 for v in half_parser.volumes)
            and "v=2" in half_snap.pending_line,
            str(half_snap.partial_volume_header),
        )

        # The secondary route brings volume-2 game number "from another path".
        for hint in pair.secondary_route:
            session.push_route_event(hint["kind"], **{k: v for k, v in hint.items() if k != "kind"})
        report.check("secondary-route events are quarantined in draft",
                     len(session.route_hints) == 2
                     and (work / "libpair" / "draft" / "pair-live" / "hints.jsonl").exists())
        report.check("secondary route cannot create a citable v2 reference",
                     not libpair.ref_exists("v0002-g0001") and libpair.search("周鹤鸣") == [])
        pin_blocked = False
        try:
            libpair.create_pin("draft:pair-live:v0001:g0004", "v0002-g0001")
        except UnknownRef:
            pin_blocked = True
        report.check("pin to an unconfirmed route claim is rejected (namespace isolation)", pin_blocked)

        # --------------------------------------------- 5. resume under brutal cuts
        remainder = pair.combined[pair.cut_before_boundary1:]
        for i in range(0, len(remainder), 5):
            session.feed(remainder[i:i + 5])
        final_sig = canonical_signature(session.parser)
        report.check("resumed 5-byte chunking reconstructs the exact reference",
                     final_sig == canonical_signature(ref_pair))
        vols = libpair.list_volumes()
        report.check("both adjacent volumes committed after verified boundaries",
                     [v["volume_no"] for v in vols] == [1, 2]
                     and [c.created for c in session.commits if c.volume_no in (1, 2)][:2] == [True, True],
                     f"commits={[(c.volume_no, c.created, c.reason) for c in session.commits]}")
        pair_index_files = sorted(p.name for p in libpair.volume_index_dir.glob("vol-*.index.json"))
        report.check("pair store has exactly two volume index documents",
                     pair_index_files == ["vol-0001.index.json", "vol-0002.index.json"], str(pair_index_files))

        # ----------------------------- 6. paper-coordinate click acceptance
        exp1 = pair.expected["vol1_last"]
        exp2 = pair.expected["vol2_first"]
        click1 = libpair.resolve_click(exp1["ref"], 5)
        click2 = libpair.resolve_click(exp2["ref"], 5)
        off1 = _move_offset(ref_pair, exp1["ref"], 5)
        off2 = _move_offset(ref_pair, exp2["ref"], 5)
        report.check(
            "search click on shared move 5 of volume-1 last game lands on paper 卷一/页22/局4/第5手",
            (click1.volume_no, click1.paper_page, click1.game_no, click1.move_no, click1.move_text)
            == (1, 22, 4, 5, pair.expected["shared_move_5"]["text"])
            and click1.offset == off1,
            str(click1.to_dict()),
        )
        report.check(
            "search click on the twin hit lands on paper 卷二/页31/局1/第5手 (no cross-volume)",
            (click2.volume_no, click2.paper_page, click2.game_no, click2.move_no, click2.move_text)
            == (2, 31, 1, 5, pair.expected["shared_move_5"]["text"])
            and click2.offset == off2 and click2.offset != click1.offset,
            str(click2.to_dict()),
        )
        hits_shared = libpair.search(pair.expected["shared_move_5"]["text"], limit=50)
        hit_keys = {(h.ref, h.move_no): (h.volume_no, h.page) for h in hits_shared if h.kind == "move"}
        report.check("shared-opening search returns both paper-distinct anchors",
                     hit_keys.get(("v0001-g0004", 5)) == (1, 22)
                     and hit_keys.get(("v0002-g0001", 5)) == (2, 31),
                     str(hit_keys))
        click_div1 = libpair.resolve_click(exp1["ref"], 7)
        click_div2 = libpair.resolve_click(exp2["ref"], 7)
        report.check("move-7 divergence resolves to the correct distinct notations/pages",
                     click_div1.move_text == "车一进一" and click_div1.paper_page == 22
                     and click_div2.move_text == "兵七进一" and click_div2.paper_page == 31,
                     f"{click_div1.move_text}@p{click_div1.paper_page} vs {click_div2.move_text}@p{click_div2.paper_page}")

        # Pin the current tail onto the search result; comparison stays read-only.
        pin = libpair.create_pin(exp1["ref"], exp2["ref"], target_move=5, note="相邻卷同开局钉选对照")
        comparison = libpair.compare_openings(exp1["ref"], exp2["ref"])
        report.check("pin comparison aligns the six identical opening moves then diverges at 7",
                     comparison["common_opening_moves"] == 6
                     and comparison["pairs"][5]["same"] is True
                     and comparison["pairs"][6]["same"] is False
                     and comparison["pairs"][6]["a"]["text"] == "车一进一"
                     and comparison["pairs"][6]["b"]["text"] == "兵七进一",
                     f"common={comparison['common_opening_moves']}")
        resolved_pin = libpair.resolve_pin(pin["pin_id"])
        report.check("resolved pin target click still lands on 卷二页31第5手",
                     resolved_pin["target"]["paper_page"] == 31
                     and resolved_pin["target"]["move_no"] == 5
                     and resolved_pin["source"]["kind"] == "committed")

        # ----------------------------- 7. retransmitted boundary idempotency
        refs_before = libpair.all_refs()
        index_bytes_before = {p.name: p.read_bytes() for p in libpair.volume_index_dir.glob("vol-*.index.json")}
        mtimes_before = {p.name: p.stat().st_mtime_ns for p in libpair.volume_index_dir.glob("vol-*.index.json")}
        for frame in (pair.boundary1, pair.boundary2, pair.boundary1, pair.boundary2):
            session.feed(frame)
        replay_reports = [c for c in session.commits if c.reason == "idempotent-replay"]
        session.finish()
        refs_after = libpair.all_refs()
        index_bytes_after = {p.name: p.read_bytes() for p in libpair.volume_index_dir.glob("vol-*.index.json")}
        mtimes_after = {p.name: p.stat().st_mtime_ns for p in libpair.volume_index_dir.glob("vol-*.index.json")}
        v2_index_count = len(list(libpair.volume_index_dir.glob(f"{Path('vol-0002.index.json').name}*")))
        report.check("repeated boundary frames are all idempotent replays", len(replay_reports) >= 4,
                     f"replay reports={len(replay_reports)}")
        report.check("old references and content hashes unchanged after boundary retransmission",
                     refs_after == refs_before and set(refs_after) == set(expected_refs()))
        report.check("volume index documents byte-identical (not regenerated)",
                     index_bytes_after == index_bytes_before and mtimes_after == mtimes_before)
        report.check("exactly one new volume-2 index document exists", v2_index_count == 1
                     and len(list(libpair.volume_index_dir.glob("vol-*.index.json"))) == 2)

        # Re-ingesting the whole pair into the same store changes nothing.
        reingest = libpair.ingest_bytes(pair.combined, source="retransmit-whole")
        report.check("whole-stream re-ingest is fully idempotent",
                     all(not c.created and c.reason == "idempotent-replay" for c in reingest.commits),
                     str([(c.volume_no, c.reason) for c in reingest.commits]))
        report.check("re-ingest leaves reference map untouched", libpair.all_refs() == refs_before)

        # Draft artifact is isolated and inspectable.
        pair_draft_path = libpair.draft_dir / "pair-live" / "preview.json"
        pair_draft = json.loads(pair_draft_path.read_text(encoding="utf-8")) if pair_draft_path.exists() else None
        report.check("draft preview artifact remains separate from committed indexes",
                     pair_draft is not None and pair_draft["session_id"] == "pair-live"
                     and len(pair_draft["route_hints"]) == 2
                     and pair_draft["snapshot"]["open_volume_nos"] == []
                     and libpair.latest_draft() is not None,
                     f"draft={pair_draft_path.exists()}")

        # ---------------------------------------------------------- 8. perf
        if with_perf:
            bench_path = work / "bench50.qipu"
            info = generate_bench_file(bench_path, 50.0)
            report.info("bench corpus", f"{info['bytes'] / 1024 / 1024:.1f} MiB, {info['games']} games, "
                                        f"{info['moves']} moves")
            data = bench_path.read_bytes()
            t0 = time.perf_counter()
            bp = IncrementalParser()
            chunk = 1 << 20
            for i in range(0, len(data), chunk):
                bp.feed(data[i:i + chunk])
            bp.finish()
            parse_seconds = time.perf_counter() - t0
            report.check("50 MiB stream fully parsed within 3.0 s (dual-core target)",
                         parse_seconds < 3.0, f"parse={parse_seconds:.3f}s "
                         f"({len(data) / 1024 / 1024 / parse_seconds:.1f} MiB/s)")

            libbench = Library(work / "libbench")
            t0 = time.perf_counter()
            bench_ingest = libbench.ingest_file(bench_path, chunk_size=1 << 20)
            build_seconds = time.perf_counter() - t0
            report.info("bench build+index", f"{build_seconds:.3f}s, commits={len(bench_ingest.commits)}")

            all_refs = list(libbench.all_refs().keys())
            rng = __import__("random").Random(424242)
            sample = [rng.choice(all_refs) for _ in range(400)]
            for ref in sample[:20]:
                libbench.open_game(ref)
            latencies = []
            for ref in sample[20:]:
                t0 = time.perf_counter()
                game = libbench.open_game(ref)
                _ = game.move_count
                latencies.append((time.perf_counter() - t0) * 1000)
            latencies.sort()
            p95 = latencies[int(round(0.95 * (len(latencies) - 1)))]
            p50 = statistics.median(latencies)
            report.check("random game open P95 within 85 ms", p95 < 85.0,
                         f"P50={p50:.2f}ms P95={p95:.2f}ms max={max(latencies):.2f}ms n={len(latencies)}")
        else:
            report.info("perf", "skipped via --no-perf")

        return report.summary()
    except AcceptanceFailure:
        return report.summary()
    finally:
        if own_root and not keep:
            shutil.rmtree(work, ignore_errors=True)


def expected_refs() -> set[str]:
    return {f"v0001-g{g:04d}" for g in range(1, 5)} | {f"v0002-g{g:04d}" for g in range(1, 3)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m qipu.acceptance",
                                     description="Run the qipu acceptance scenario")
    parser.add_argument("--root", help="directory for fixtures and stores (default: temp dir)")
    parser.add_argument("--no-perf", action="store_true", help="skip the 50 MiB performance checks")
    parser.add_argument("--keep", action="store_true", help="keep the temporary workspace")
    args = parser.parse_args(argv)
    return run_acceptance(args.root, with_perf=not args.no_perf, keep=args.keep)


if __name__ == "__main__":
    sys.exit(main())
