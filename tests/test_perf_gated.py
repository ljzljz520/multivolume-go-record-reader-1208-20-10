"""Hard performance targets from the brief, opt-in because they synthesize ~50 MiB.

Run under the same dual-core affinity as acceptance for the headline number::

    QIPU_RUN_PERF=1 taskset -c 0,1 python3 -m unittest tests.test_perf_gated -v

The 120k-game guide target additionally exercises the four-core parallel search
path (``QIPU_RUN_PERF=1`` alone keeps it enabled; set workers explicitly in code).
"""

import os
import random
import tempfile
import time
import unittest
from pathlib import Path


@unittest.skipUnless(os.environ.get("QIPU_RUN_PERF") == "1",
                     "set QIPU_RUN_PERF=1 to run the 50 MiB performance test")
class PerformanceThresholdTests(unittest.TestCase):
    def test_50mib_parse_and_random_open_p95(self):
        from qipu.fixtures import generate_bench_file
        from qipu.parser import IncrementalParser
        from qipu.store import Library

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "bench50.qipu"
            info = generate_bench_file(path, 50.0)
            data = path.read_bytes()
            self.assertGreaterEqual(len(data), 50 * 1024 * 1024)
            self.assertGreater(info["games"], 1000)

            parser = IncrementalParser()
            t0 = time.perf_counter()
            for i in range(0, len(data), 1 << 20):
                parser.feed(data[i:i + (1 << 20)])
            parser.finish()
            parse_s = time.perf_counter() - t0
            self.assertLess(parse_s, 3.0, f"50 MiB parse took {parse_s:.3f}s")
            self.assertEqual(len(parser.volumes), 10)

            lib = Library(Path(td) / "libbench")
            lib.ingest_file(path)
            refs = list(lib.all_refs())
            rng = random.Random(7)
            sample = [rng.choice(refs) for _ in range(min(400, len(refs)))]
            for ref in sample[:20]:
                lib.open_game(ref)
            latencies = []
            for ref in sample[20:]:
                t = time.perf_counter()
                lib.open_game(ref)
                latencies.append((time.perf_counter() - t) * 1000)
            latencies.sort()
            p95 = latencies[min(len(latencies) - 1, int(0.95 * (len(latencies) - 1)))]
            self.assertLess(p95, 85.0, f"random open P95 {p95:.2f}ms")
            print(f"\n[perf-gated] parse={parse_s:.3f}s "
                  f"({len(data) / 1024 / 1024 / parse_s:.1f} MiB/s); "
                  f"open P95={p95:.3f}ms n={len(latencies)}")


@unittest.skipUnless(os.environ.get("QIPU_RUN_PERF") == "1",
                     "set QIPU_RUN_PERF=1 to run the 120k-game search test")
class LargeCorpusSearchTests(unittest.TestCase):
    """Headline: four cores, 120k games, first 30 hits under 1.6 seconds."""

    GAME_TARGET = 120_000
    LATENCY_BUDGET_S = 1.6
    WORKERS = 4
    QUERIES = ("炮二平五", "马8进7", "屏风马", "性能语料十二万卷")

    def test_first_page_under_budget_on_four_cores(self):
        from qipu.fixtures import generate_large_guide_corpus
        from qipu.store import Library

        with tempfile.TemporaryDirectory() as td:
            stream = Path(td) / "corpus120k.qipu"
            info = generate_large_guide_corpus(stream, games=self.GAME_TARGET)
            self.assertGreaterEqual(info["games"], self.GAME_TARGET)
            lib = Library(Path(td) / "lib", search_workers=self.WORKERS)
            lib.ingest_file(stream)
            self.assertEqual(len(lib.all_refs()), self.GAME_TARGET)

            for query in self.QUERIES:
                # Warm the page cache / FTS, then measure fresh runs.
                lib.search(query, limit=30, workers=self.WORKERS)
                timings = []
                for _ in range(5):
                    t0 = time.perf_counter()
                    hits = lib.search(query, limit=30, workers=self.WORKERS)
                    timings.append(time.perf_counter() - t0)
                median = sorted(timings)[len(timings) // 2]
                self.assertEqual(len(hits), 30)
                self.assertLess(
                    median, self.LATENCY_BUDGET_S,
                    f"{query!r} median {median:.3f}s exceeds {self.LATENCY_BUDGET_S}s",
                )
                # Parallel and serial pages must be identical (no sharding skew).
                serial = [(h.ref, h.move_no, h.kind)
                          for h in lib.search(query, limit=30, workers=1)]
                parallel = [(h.ref, h.move_no, h.kind) for h in hits]
                self.assertEqual(serial, parallel, query)
                print(f"\n[perf-120k] {query}: median={median:.3f}s "
                      f"min={min(timings):.3f}s workers={self.WORKERS}")


if __name__ == "__main__":
    unittest.main()
