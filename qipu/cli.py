"""Command line interface for the qipu reader engine."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Sequence

from .acceptance import run_acceptance
from .fixtures import build_corpus_ten_volumes, build_special_pair, generate_bench_file
from .parser import IncrementalParser, check_chunk_cuts, parse_all
from .store import Library


def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def cmd_gen(args: argparse.Namespace) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    if args.kind in ("corpus10", "all"):
        path = out / "corpus10.qipu"
        path.write_bytes(build_corpus_ten_volumes())
        print(f"wrote {path} ({path.stat().st_size} bytes)")
    if args.kind in ("pair", "all"):
        pair = build_special_pair()
        (out / "special_pair.qipu").write_bytes(pair.combined)
        (out / "pair_vol1_segment.qipu").write_bytes(pair.vol1_segment + pair.boundary1)
        (out / "pair_vol2_segment.qipu").write_bytes(pair.vol2_segment + pair.boundary2)
        print(f"wrote {out/'special_pair.qipu'} ({len(pair.combined)} bytes)")
    if args.kind in ("bench", "all"):
        info = generate_bench_file(out / f"bench{args.size_mb:g}m.qipu", args.size_mb)
        print(f"wrote {info['path']} ({info['bytes']} bytes, {info['games']} games)")
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    lib = Library(args.store)
    result = None
    for file in args.files:
        print(f"ingesting {file} -> {args.store}", flush=True)
        result = lib.ingest_file(file, chunk_size=args.chunk_kb * 1024)
        for c in result.commits:
            print(f"  volume v{c.volume_no}: {c.reason} refs={len(c.refs)} {c.index_path}")
        if result.draft and result.draft.get("open_volume_nos"):
            print(f"  draft preview open volumes: {result.draft['open_volume_nos']}")
    _print_json(lib.list_volumes())
    return 0


def cmd_volumes(args: argparse.Namespace) -> int:
    lib = Library(args.store)
    if args.verbose:
        for v in lib.list_volumes():
            idx = lib.get_volume_index(v["volume_no"])
            print(f"卷{v['volume_no']} 《{v['title']}》 纸页 {v['page0']}-{v['page1']} "
                  f"局数={v['game_count']} 索引={v['index_file']}")
            for g in idx["games"]:
                print(f"    局{g['game_no']:>2} 页{g['paper_page']:<4} {g['red']} vs {g['black']} "
                      f"手数={g['move_count']} ref={g['ref']}")
    else:
        _print_json(lib.list_volumes())
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    lib = Library(args.store)
    hits = lib.search(args.query, limit=args.limit)
    if args.json:
        _print_json([h.to_dict() for h in hits])
        return 0
    for h in hits:
        anchor = f"第{h.move_no}手 {h.move_text}" if h.kind == "move" else f"第1手 {h.snippet}"
        print(f"[卷{h.volume_no} 页{h.page} 局{h.game_no}] {h.ref} "
              f"{h.red} vs {h.black} :: {anchor}")
    print(f"{len(hits)} hit(s)")
    return 0


def cmd_game(args: argparse.Namespace) -> int:
    lib = Library(args.store)
    target = lib.resolve_click(args.ref, args.move)
    if args.json:
        _print_json(target.to_dict())
        return 0
    game = lib.open_game(args.ref)
    print(f"卷{game.volume_no} 《{target.volume_title}》 纸页{game.page} 局{game.g}  "
          f"{game.red} vs {game.black}  {game.result}  {game.date} {game.event}")
    for m in game.moves:
        marker = " <==" if args.move is not None and m.n == args.move else ""
        coord = f" [{m.coord}]" if m.coord else ""
        print(f"{m.n:>3}. {m.text}{coord} (offset={m.offset}){marker}")
    for i, c in enumerate(game.comments, 1):
        print(f"棋评{i}: {c}")
    return 0


def cmd_check_cuts(args: argparse.Namespace) -> int:
    data = Path(args.file).read_bytes()
    if args.reference:
        p = parse_all(data)
        print(f"reference: {len(p.volumes)} volumes, {len(p.closed_order)} closed games, "
              f"{len(data)} bytes")
    report = check_chunk_cuts(
        data,
        every_two_chunk=args.every_cut,
        token_cuts=not args.no_token_cuts,
        byte_by_byte=args.byte_by_byte,
    )
    print(f"checked {report.tested} chunkings; ok={report.ok}; byte_by_byte_ok={report.byte_by_byte_ok}")
    for failure in report.failures[:10]:
        print(f"  FAIL cut={failure['cut']} ({failure['label']}): {failure['reason']}")
    return 0 if report.ok else 1


def cmd_bench(args: argparse.Namespace) -> int:
    if Path(args.file).exists():
        path = Path(args.file)
        info = {"path": str(path), "bytes": path.stat().st_size}
    else:
        info = generate_bench_file(args.file or f"/tmp/qipu-bench{args.size_mb:g}m.qipu", args.size_mb)
        path = Path(info["path"])
    data = path.read_bytes()
    t0 = time.perf_counter()
    parser = IncrementalParser()
    for i in range(0, len(data), 1 << 20):
        parser.feed(data[i:i + (1 << 20)])
    parser.finish()
    elapsed = time.perf_counter() - t0
    print(f"parse {len(data)/1024/1024:.1f} MiB in {elapsed:.3f}s "
          f"({len(data)/1024/1024/elapsed:.1f} MiB/s); volumes={len(parser.volumes)}")
    if args.store:
        lib = Library(args.store)
        t0 = time.perf_counter()
        result = lib.ingest_file(path)
        print(f"build+index in {time.perf_counter()-t0:.3f}s; commits={len(result.commits)}")
        refs = list(lib.all_refs())
        import random
        rng = random.Random(7)
        sample = [rng.choice(refs) for _ in range(min(400, len(refs)))]
        for ref in sample[:20]:
            lib.open_game(ref)
        lat = []
        for ref in sample[20:]:
            t = time.perf_counter()
            lib.open_game(ref)
            lat.append((time.perf_counter() - t) * 1000)
        lat.sort()
        p95 = lat[min(len(lat) - 1, int(0.95 * (len(lat) - 1)))] if lat else 0
        print(f"random open n={len(lat)} P50={lat[len(lat)//2]:.2f}ms P95={p95:.2f}ms max={max(lat):.2f}ms")
    return 0 if elapsed < 3.0 else 2


def cmd_acceptance(args: argparse.Namespace) -> int:
    return run_acceptance(args.root, with_perf=not args.no_perf, keep=args.keep)


def cmd_serve(args: argparse.Namespace) -> int:
    from .webapp import serve

    serve(args.store, host=args.host, port=args.port)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="qipu", description="分卷棋谱阅读器引擎 (qipu-stream/1)")
    sub = p.add_subparsers(dest="command", required=True)

    g = sub.add_parser("gen", help="generate fixture corpora")
    g.add_argument("--out", default="fixtures-generated")
    g.add_argument("--kind", choices=["corpus10", "pair", "bench", "all"], default="all")
    g.add_argument("--size-mb", type=float, default=50.0)
    g.set_defaults(func=cmd_gen)

    b = sub.add_parser("build", help="ingest complete qipu files into a store")
    b.add_argument("--store", required=True)
    b.add_argument("files", nargs="+")
    b.add_argument("--chunk-kb", type=int, default=1024)
    b.set_defaults(func=cmd_build)

    v = sub.add_parser("volumes", help="list committed volumes")
    v.add_argument("--store", required=True)
    v.add_argument("--verbose", action="store_true")
    v.set_defaults(func=cmd_volumes)

    s = sub.add_parser("search", help="search committed index; hits carry 卷/页/局/手 anchors")
    s.add_argument("--store", required=True)
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=50)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_search)

    gm = sub.add_parser("game", help="open one game reference and its moves")
    gm.add_argument("--store", required=True)
    gm.add_argument("ref", help="e.g. v0001-g0004")
    gm.add_argument("--move", type=int, default=None, help="highlight/anchor move number")
    gm.add_argument("--json", action="store_true")
    gm.set_defaults(func=cmd_game)

    cc = sub.add_parser("check-cuts", help="verify chunk-boundary invariance for a file")
    cc.add_argument("file")
    cc.add_argument("--every-cut", action="store_true", help="test every two-chunk split (slow on big files)")
    cc.add_argument("--byte-by-byte", action="store_true")
    cc.add_argument("--no-token-cuts", action="store_true")
    cc.add_argument("--reference", action="store_true")
    cc.set_defaults(func=cmd_check_cuts)

    bn = sub.add_parser("bench", help="throughput and random-open latency benchmark")
    bn.add_argument("file", nargs="?", default=None)
    bn.add_argument("--size-mb", type=float, default=50.0)
    bn.add_argument("--store", default=None)
    bn.set_defaults(func=cmd_bench)

    ac = sub.add_parser("acceptance", help="run the full acceptance scenario")
    ac.add_argument("--root", default=None)
    ac.add_argument("--no-perf", action="store_true")
    ac.add_argument("--keep", action="store_true")
    ac.set_defaults(func=cmd_acceptance)

    sv = sub.add_parser("serve", help="start the web reader")
    sv.add_argument("--store", required=True)
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8765)
    sv.set_defaults(func=cmd_serve)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except BrokenPipeError:
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
