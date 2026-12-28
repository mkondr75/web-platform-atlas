#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
backend/open_api_server.py — Minimal Read-Only Open HTTP/JSON API for Web Platform Atlas.

Zero external dependencies (Python 3.11+ stdlib only), zero regex.
Serves read-only queries directly over the modular SQLite SSOT (`db_v2/store/`):
  - GET /health
  - GET /api/v1/specs
  - GET /api/v1/specs/<spec_id>/chapters
  - GET /api/v1/specs/<spec_id>/chapters/<chapter_idx>
  - GET /api/v1/search?q=<term>&limit=<n>
  - GET /api/v1/units?spec=<spec_id>&kind=<kind>&q=<term>&limit=<n>
"""

import argparse
import http.server
import json
import os
import sqlite3
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse


def _connect_ro(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _is_safe_spec_id(spec_id: str) -> bool:
    if not spec_id or len(spec_id) > 128:
        return False
    for ch in spec_id:
        if not (ch.isalnum() or ch in ("-", "_", ".")):
            return False
    return ".." not in spec_id


class ReadOnlyAtlasStore:
    """Minimal read-only facade over db_v2/store/."""

    def __init__(self, store_dir: str) -> None:
        self.store_dir = os.path.abspath(store_dir)
        self.catalog_path = os.path.join(self.store_dir, "catalog.db")
        self.glossary_path = os.path.join(self.store_dir, "glossary_en.db")
        if not os.path.isfile(self.catalog_path):
            raise FileNotFoundError(f"catalog.db not found in {self.store_dir}")

    def list_specs(self) -> List[Dict[str, Any]]:
        with _connect_ro(self.catalog_path) as conn:
            rows = conn.execute(
                "SELECT spec_id, title, shortname, url, tier, slots_count, chapters_count "
                "FROM specs ORDER BY spec_id"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_chapters(self, spec_id: str) -> Optional[List[Dict[str, Any]]]:
        if not _is_safe_spec_id(spec_id):
            return None
        spec_db = os.path.join(self.store_dir, "specs", f"{spec_id}.db")
        if not os.path.isfile(spec_db):
            return None
        with _connect_ro(spec_db) as conn:
            rows = conn.execute(
                "SELECT chapter_idx, semantic_id, title, level, slots_count "
                "FROM chapters ORDER BY chapter_idx"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_chapter(self, spec_id: str, chapter_idx: int) -> Optional[Dict[str, Any]]:
        if not _is_safe_spec_id(spec_id):
            return None
        spec_db = os.path.join(self.store_dir, "specs", f"{spec_id}.db")
        if not os.path.isfile(spec_db):
            return None
        with _connect_ro(spec_db) as conn:
            ch = conn.execute(
                "SELECT chapter_idx, semantic_id, title, level, slots_count "
                "FROM chapters WHERE chapter_idx = ?",
                (chapter_idx,),
            ).fetchone()
            if ch is None:
                return None
            slots = [
                {
                    "slot_id": r["slot_id"],
                    "orig_hash_hex": r["orig_hash"].hex() if isinstance(r["orig_hash"], (bytes, bytearray)) else str(r["orig_hash"]),
                    "tag": r["tag"],
                    "text_en": r["text_en"],
                    "byte_start": r["byte_start"],
                    "byte_end": r["byte_end"],
                }
                for r in conn.execute(
                    "SELECT slot_id, orig_hash, tag, text_en, byte_start, byte_end "
                    "FROM slots WHERE chapter_idx = ? ORDER BY slot_id",
                    (chapter_idx,),
                ).fetchall()
            ]
            return {"spec_id": spec_id, "chapter": dict(ch), "slots_count": len(slots), "slots": slots}

    def search_glossary(self, query: str, limit: int = 25) -> List[Dict[str, Any]]:
        if not query or not os.path.isfile(self.glossary_path):
            return []
        like_pat = f"%{query.strip()}%"
        with _connect_ro(self.glossary_path) as conn:
            rows = conn.execute(
                "SELECT term_id, canonical_key, term_en, defining_spec, anchor_url, total_usages "
                "FROM glossary_en WHERE term_en LIKE ? OR canonical_key LIKE ? "
                "ORDER BY total_usages DESC LIMIT ?",
                (like_pat, like_pat, max(1, min(limit, 200))),
            ).fetchall()
            return [dict(r) for r in rows]

    def query_units(self, spec_id: str, kind: str = "", query: str = "", limit: int = 50) -> Optional[List[Dict[str, Any]]]:
        if not _is_safe_spec_id(spec_id):
            return None
        spec_db = os.path.join(self.store_dir, "specs", f"{spec_id}.db")
        if not os.path.isfile(spec_db):
            return None
        clauses: List[str] = []
        params: List[Any] = []
        if kind:
            clauses.append("unit_kind = ?")
            params.append(kind)
        if query:
            clauses.append("(title LIKE ? OR semantic_id LIKE ?)")
            like_pat = f"%{query.strip()}%"
            params.extend([like_pat, like_pat])
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(limit, 200)))
        with _connect_ro(spec_db) as conn:
            rows = conn.execute(
                f"SELECT unit_id, chapter_idx, unit_kind, semantic_id, title, slot_start, slot_end "
                f"FROM units {where_sql} ORDER BY unit_id LIMIT ?",
                tuple(params),
            ).fetchall()
            return [dict(r) for r in rows]


def _make_handler(store: ReadOnlyAtlasStore):
    class OpenAtlasHandler(http.server.BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = parse_qs(parsed.query)

            if path == "/health":
                self._send_json(200, {"status": "ok", "mode": "read_only_open_api"})
                return
            if path == "/api/v1/specs":
                specs = store.list_specs()
                self._send_json(200, {"specs_count": len(specs), "specs": specs})
                return
            if path == "/api/v1/search":
                q = (qs.get("q") or [""])[0]
                limit = int((qs.get("limit") or ["25"])[0])
                items = store.search_glossary(q, limit=limit)
                self._send_json(200, {"query": q, "results_count": len(items), "results": items})
                return
            if path == "/api/v1/units":
                spec_id = (qs.get("spec") or [""])[0]
                kind = (qs.get("kind") or [""])[0]
                q = (qs.get("q") or [""])[0]
                limit = int((qs.get("limit") or ["50"])[0])
                items = store.query_units(spec_id, kind=kind, query=q, limit=limit)
                if items is None:
                    self._send_json(404, {"error": "spec_not_found", "spec_id": spec_id})
                    return
                self._send_json(200, {"spec_id": spec_id, "units_count": len(items), "units": items})
                return

            parts = [unquote(p) for p in path.strip("/").split("/")]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "v1" and parts[2] == "specs":
                chapters = store.list_chapters(parts[3])
                if chapters is None:
                    self._send_json(404, {"error": "spec_not_found", "spec_id": parts[3]})
                    return
                self._send_json(200, {"spec_id": parts[3], "chapters_count": len(chapters), "chapters": chapters})
                return
            if (
                len(parts) == 5
                and parts[0] == "api"
                and parts[1] == "v1"
                and parts[2] == "specs"
                and parts[4] == "chapters"
            ):
                chapters = store.list_chapters(parts[3])
                if chapters is None:
                    self._send_json(404, {"error": "spec_not_found", "spec_id": parts[3]})
                    return
                self._send_json(200, {"spec_id": parts[3], "chapters_count": len(chapters), "chapters": chapters})
                return
            if (
                len(parts) == 6
                and parts[0] == "api"
                and parts[1] == "v1"
                and parts[2] == "specs"
                and parts[4] == "chapters"
                and parts[5].isdigit()
            ):
                detail = store.get_chapter(parts[3], int(parts[5]))
                if detail is None:
                    self._send_json(404, {"error": "chapter_not_found"})
                    return
                self._send_json(200, detail)
                return

            self._send_json(404, {"error": "not_found", "path": path})

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    return OpenAtlasHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="Web Platform Atlas Read-Only Open API Server")
    parser.add_argument("--store-dir", default="db_v2/store", help="Path to db_v2/store")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Bind port (default: 8080)")
    args = parser.parse_args()

    store = ReadOnlyAtlasStore(args.store_dir)
    server = http.server.ThreadingHTTPServer((args.host, args.port), _make_handler(store))
    print(f"[*] Web Platform Atlas Open API listening on http://{args.host}:{args.port} (store={store.store_dir})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
