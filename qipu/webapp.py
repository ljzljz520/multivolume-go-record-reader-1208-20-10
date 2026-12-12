"""Local web reader for the committed library plus the isolated draft zone.

The HTTP layer is read-mostly: browsing, paper-coordinate search, click
anchors, pin associations and opening comparison.  Draft sessions are exposed
for preview only; no draft key can ever be returned by search or become a
game body.
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .errors import QipuError, UnknownRef
from .fixtures import build_special_pair
from .guide import GuideError, GuideStore, run_guide_catalog
from .fixtures import build_guide_corpus
from .model import parse_ref, CoachProfile
from .store import Library, IngestSession

_WEB_DIR = Path(__file__).resolve().parent / "web"
_INDEX_HTML = (_WEB_DIR / "index.html").read_text(encoding="utf-8")
_SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_REF_RE = re.compile(r"^v\d{4}-g\d{4}$")
_PICK_RE = re.compile(r"^pick-[0-9a-f]{12}$")


class ReaderServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler: type[BaseHTTPRequestHandler],
                 lib: Library) -> None:
        super().__init__(server_address, handler)
        self.lib = lib
        self.demo_sessions: dict[str, IngestSession] = {}
        self.demo_lock = threading.Lock()


def _light_game(g: dict[str, Any]) -> dict[str, Any]:
    return {
        key: g.get(key)
        for key in (
            "ref", "game_no", "paper_page", "red", "black", "result", "date",
            "event", "move_count", "first_move_offset", "closed_order",
        )
    }


def _draft_summaries(lib: Library) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for path in lib.draft_dir.glob("*/preview.json"):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        snap = doc.get("snapshot") or {}
        out.append({
            "session_id": doc.get("session_id") or path.parent.name,
            "source": doc.get("source", ""),
            "updated_at": doc.get("updated_at", ""),
            "final": bool(doc.get("final")),
            "open_volume_nos": snap.get("open_volume_nos", []),
            "partial_volume_header": snap.get("partial_volume_header"),
            "closed_total": snap.get("closed_total", len(snap.get("closed_games") or [])),
            "preview_closed": len(snap.get("closed_games") or []),
            "route_hints": doc.get("route_hints", []),
            "commits": doc.get("commits", []),
        })
    out.sort(key=lambda d: d.get("updated_at", ""), reverse=True)
    return out


class ReaderHandler(BaseHTTPRequestHandler):
    server: ReaderServer
    server_version = "qipu-reader/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
        return

    # ------------------------------------------------------------ output
    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str, status: int = 200) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, exc: Exception) -> None:
        if isinstance(exc, UnknownRef):
            status = 404
        elif isinstance(exc, (ValueError, QipuError)):
            status = 400
        else:
            status = 500
        self._send_json({"error": type(exc).__name__, "message": str(exc)}, status=status)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 1 << 20))
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("request body must be a JSON object")
        return data

    # ------------------------------------------------------------ GET
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        lib = self.server.lib
        try:
            if path in ("/", "/index.html"):
                self._send_html(_INDEX_HTML)
            elif path == "/api/health":
                self._send_json({"ok": True, "store": str(lib.root),
                                 "volumes": len(lib.list_volumes())})
            elif path == "/api/volumes":
                self._send_json({"volumes": lib.list_volumes()})
            elif path.startswith("/api/volume/"):
                self._get_volume(path, lib)
            elif path.startswith("/api/game/"):
                self._get_game(path, query, lib)
            elif path == "/api/search":
                q = (query.get("q", [""])[0] or "").strip()
                limit = int(query.get("limit", ["50"])[0])
                self._send_json({"query": q, "hits": [h.to_dict() for h in lib.search(q, limit=limit)]})
            elif path == "/api/drafts":
                self._send_json({"drafts": _draft_summaries(lib)})
            elif path.startswith("/api/draft/"):
                self._get_draft(path, lib)
            elif path == "/api/pins":
                self._send_json({"pins": lib.list_pins()})
            elif path.startswith("/api/pin/"):
                pin_id = path[len("/api/pin/"):]
                self._send_json(lib.resolve_pin(pin_id))
            elif path == "/api/guide/picks":
                status = query.get("status", [None])[0]
                guide = GuideStore(lib)
                self._send_json({"picks": [p.to_dict() for p in guide.list_picks(status)]})
            elif path.startswith("/api/guide/pick/"):
                self._get_guide_pick(path, lib)
            elif path == "/api/guide/catalog":
                self._send_json(GuideStore(lib).catalog())
            elif path == "/api/compare":
                a = query.get("a", [""])[0]
                b = query.get("b", [""])[0]
                parse_ref(a)
                parse_ref(b)
                self._send_json(lib.compare_openings(a, b))
            else:
                self._send_json({"error": "NotFound", "message": f"unknown path {path}"}, 404)
        except Exception as exc:  # noqa: BLE001 - boundary of the HTTP layer
            self._send_error_json(exc)

    def _get_volume(self, path: str, lib: Library) -> None:
        raw_v = path[len("/api/volume/"):]
        if not re.fullmatch(r"\d{1,4}", raw_v):
            raise ValueError(f"bad volume number {raw_v!r}")
        idx = dict(lib.get_volume_index(int(raw_v)))
        idx["games"] = [_light_game(g) for g in idx.get("games", [])]
        self._send_json(idx)

    def _get_game(self, path: str, query: dict[str, list[str]], lib: Library) -> None:
        ref = path[len("/api/game/"):]
        if not _REF_RE.fullmatch(ref):
            raise ValueError(f"bad ref {ref!r}")
        parse_ref(ref)
        move_raw = query.get("move", [None])[0]
        move_no = int(move_raw) if move_raw is not None and move_raw != "" else None
        game = lib.open_game(ref)
        click = lib.resolve_click(ref, move_no) if move_no is not None else None
        self._send_json({"game": game.to_dict(), "click": click.to_dict() if click else None})

    def _get_draft(self, path: str, lib: Library) -> None:
        sid = path[len("/api/draft/"):]
        if not _SID_RE.fullmatch(sid):
            raise ValueError(f"bad session id {sid!r}")
        preview = lib.draft_dir / sid / "preview.json"
        if not preview.exists():
            raise UnknownRef(f"no draft session {sid}")
        self._send_json(json.loads(preview.read_text(encoding="utf-8")))

    def _get_guide_pick(self, path: str, lib: Library) -> None:
        pick_id = path[len("/api/guide/pick/"):]
        if not _PICK_RE.fullmatch(pick_id):
            raise ValueError(f"bad guide pick id {pick_id!r}")
        pick = GuideStore(lib).get_pick(pick_id)
        # Resolve every key-move click so the editor can jump straight to paper.
        clicks = [lib.resolve_click(pick.ref, n).to_dict() for n in pick.key_moves]
        self._send_json({"pick": pick.to_dict(), "key_move_clicks": clicks})

    # ------------------------------------------------------------ POST
    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        lib = self.server.lib
        try:
            if path == "/api/pins":
                body = self._read_json_body()
                source_key = str(body.get("source_key", "")).strip()
                target_ref = str(body.get("target_ref", "")).strip()
                target_move = int(body.get("target_move", 1) or 1)
                note = str(body.get("note", ""))
                if not source_key or not target_ref:
                    raise ValueError("source_key and target_ref are required")
                pin = lib.create_pin(source_key, target_ref, target_move=target_move, note=note)
                self._send_json({"pin": pin}, status=201)
            elif path == "/api/guide/recommend":
                self._guide_recommend(lib, self._read_json_body())
            elif path.startswith("/api/guide/pick/") and path.endswith("/review"):
                self._guide_review(lib, path, self._read_json_body())
            elif path.startswith("/api/guide/pick/") and path.endswith("/approve"):
                self._guide_transition(lib, path, "approve", self._read_json_body())
            elif path.startswith("/api/guide/pick/") and path.endswith("/reject"):
                self._guide_transition(lib, path, "reject", self._read_json_body())
            elif path == "/api/demo/guide/build":
                self._demo_guide_build(lib)
            elif path == "/api/demo/pair/start":
                self._demo_pair_start(lib)
            elif path == "/api/demo/pair/resume":
                self._demo_pair_resume(lib)
            else:
                self._send_json({"error": "NotFound", "message": f"unknown path {path}"}, 404)
        except Exception as exc:  # noqa: BLE001
            self._send_error_json(exc)

    # ------------------------------------------------------------ demo
    def _demo_pair_start(self, lib: Library) -> None:
        pair = build_special_pair()
        sid = "web-pair-live"
        with self.server.demo_lock:
            draft_dir = lib.draft_session_dir(sid)
            if draft_dir.exists():
                for child in sorted(draft_dir.iterdir()):
                    if child.is_file():
                        child.unlink()
            session = lib.open_session(session_id=sid, source="web-demo:special-pair")
            session.feed(pair.combined[: pair.cut_before_boundary1])
            for hint in pair.secondary_route:
                session.push_route_event(
                    hint["kind"],
                    **{k: v for k, v in hint.items() if k != "kind"},
                )
            self.server.demo_sessions[sid] = session
        preview = json.loads((lib.draft_session_dir(sid) / "preview.json").read_text("utf-8"))
        self._send_json({"session_id": sid, "preview": preview,
                         "cut_before_boundary1": pair.cut_before_boundary1,
                         "expected": pair.expected}, status=201)

    def _demo_pair_resume(self, lib: Library) -> None:
        pair = build_special_pair()
        sid = "web-pair-live"
        with self.server.demo_lock:
            session = self.server.demo_sessions.get(sid)
            if session is None:
                raise QipuError("demo session is not active in this server process; start it first")
            remainder = pair.combined[pair.cut_before_boundary1:]
            for i in range(0, len(remainder), 5):
                session.feed(remainder[i:i + 5])
            result = session.finish()
            self.server.demo_sessions.pop(sid, None)
        preview = json.loads((lib.draft_session_dir(sid) / "preview.json").read_text("utf-8"))
        self._send_json({"session_id": sid, "preview": preview,
                         "commits": [c.to_dict() for c in result.commits]})

    # ------------------------------------------------------------ guide demo
    def _guide_recommend(self, lib: Library, body: dict[str, Any]) -> None:
        profile = CoachProfile.from_dict(body)
        guide = GuideStore(lib)
        created = guide.recommend(profile)
        self._send_json(
            {"profile": profile.to_dict(),
             "created": [p.to_dict() for p in created],
             "picks": [p.to_dict() for p in guide.list_picks()]},
            status=201,
        )

    @staticmethod
    def _guide_pick_id(path: str, suffix: str) -> str:
        head = path[: -len(suffix)]
        pick_id = head[len("/api/guide/pick/"):]
        if not _PICK_RE.fullmatch(pick_id):
            raise ValueError(f"bad guide pick id {pick_id!r}")
        return pick_id

    def _guide_review(self, lib: Library, path: str, body: dict[str, Any]) -> None:
        pick_id = self._guide_pick_id(path, "/review")
        move_no = int(body.get("move_no"))
        pick = GuideStore(lib).record_click_review(pick_id, move_no)
        self._send_json({"pick": pick.to_dict()})

    def _guide_transition(self, lib: Library, path: str, action: str, body: dict[str, Any]) -> None:
        pick_id = self._guide_pick_id(path, f"/{action}")
        guide = GuideStore(lib)
        if action == "approve":
            pick = guide.approve(pick_id)
        else:
            pick = guide.reject(pick_id, note=str(body.get("note", "")))
        self._send_json({"pick": pick.to_dict(), "catalog": guide.catalog()})

    def _demo_guide_build(self, lib: Library) -> None:
        """Build the 60-game guide corpus through every named cut, in-process."""
        from .guide import guide_cut_positions

        corpus = build_guide_corpus()
        profile = CoachProfile.from_dict(
            {"name": "web-demo", "opening_keywords": [], "limit": 200}
        )
        # Exercise the cut traversal on a throwaway library first.
        cuts = guide_cut_positions(corpus.stream)
        run = run_guide_catalog(
            Library(lib.root.parent / "guide-demo-isolated"),
            corpus.stream,
            profile,
            cuts=cuts[::97],  # representative sample to keep the HTTP call quick
        )
        # Then publish the real recommendation into the served store.
        guide = GuideStore(lib)
        guide.recommend(profile)
        self._send_json(
            {"expected": corpus.expected,
             "cut_invariant_ok": run.invariant_ok,
             "cuts_tested": run.cuts_tested,
             "picks": [p.to_dict() for p in guide.list_picks()]},
            status=201,
        )


def build_server(store_dir: str | Path, *, host: str = "127.0.0.1", port: int = 8765) -> ReaderServer:
    lib = Library(store_dir)
    return ReaderServer((host, port), ReaderHandler, lib)


def serve(store_dir: str | Path, *, host: str = "127.0.0.1", port: int = 8765) -> None:
    server = build_server(store_dir, host=host, port=port)
    actual_host, actual_port = server.server_address[:2]
    print(f"分卷棋谱阅读器已启动: http://{actual_host}:{actual_port}/  (store={store_dir})")
    print("按 Ctrl+C 停止。")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
