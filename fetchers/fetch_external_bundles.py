#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fetchers/fetch_external_bundles.py — Единый детерминированный загрузчик внешних бандлов
(html5lib-tests, WPT MANIFEST-*.json.gz, w3c/webref curated, MDN BCD) в fetchers/external/
с проверкой целостности, SHA-256 и локальными manifest.json (0 regex).
"""

import gzip
import hashlib
import json
import os
import sys
import tarfile
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton
from io_kit import atomic_write_json, read_json

USER_AGENT = "WebPlatformAtlas/1.0 (+https://github.com/web-platform-atlas)"

HTML5LIB_ZIP_URL = "https://github.com/html5lib/html5lib-tests/archive/refs/heads/master.zip"
WPT_RELEASES_API = "https://api.github.com/repos/web-platform-tests/wpt/releases/latest"
WPT_RELEASES_LIST_API = "https://api.github.com/repos/web-platform-tests/wpt/releases?per_page=10"
WEBREF_CURATED_URL = "https://github.com/w3c/webref/archive/refs/heads/curated.tar.gz"
MDN_BCD_MIRRORS = (
    "https://unpkg.com/@mdn/browser-compat-data/data.json",
    "https://cdn.jsdelivr.net/npm/@mdn/browser-compat-data/data.json",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rel_posix(path: str) -> str:
    return os.path.relpath(path, _ROOT_DIR).replace("\\", "/")


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _http_headers(accept: str = "*/*") -> Dict[str, str]:
    headers = {"User-Agent": USER_AGENT, "Accept": accept}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _download_stream_atomic(url: str, dest_path: str, timeout: int) -> Tuple[int, str]:
    """Потоково скачивает URL в dest_path через .tmp + os.replace и возвращает (size_bytes, sha256)."""
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    tmp_path = dest_path + ".tmp"
    req = urllib.request.Request(url, headers=_http_headers())
    h = hashlib.sha256()
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            with open(tmp_path, "wb") as out_fh:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    out_fh.write(chunk)
                    h.update(chunk)
                    total += len(chunk)
        if total == 0:
            raise ValueError(f"Пустой ответ (0 байт) при загрузке {url}")
        os.replace(tmp_path, dest_path)
        return total, h.hexdigest()
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _http_get_json(url: str, timeout: int) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers=_http_headers("application/vnd.github+json"))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"Ожидался JSON-объект от {url}")
    return doc

def _http_get_json_list(url: str, timeout: int) -> List[Dict[str, Any]]:
    req = urllib.request.Request(url, headers=_http_headers("application/vnd.github+json"))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, list):
        raise ValueError(f"Ожидался JSON-массив от {url}")
    return [item for item in doc if isinstance(item, dict)]


def _extract_manifest_sha(asset_name: str) -> str:
    if not (asset_name.startswith("MANIFEST-") and asset_name.endswith(".json.gz")):
        return ""
    mid = asset_name[len("MANIFEST-"):-len(".json.gz")].strip().lower()
    if len(mid) == 40 and all(ch in "0123456789abcdef" for ch in mid):
        return mid
    return ""

def _pick_latest_wpt_manifest_asset(
    releases: List[Dict[str, Any]],
) -> Tuple[str, str, Dict[str, Any]]:
    for rel_doc in releases:
        if rel_doc.get("draft"):
            continue
        for asset in (rel_doc.get("assets") or []):
            if not isinstance(asset, dict):
                continue
            aname = str(asset.get("name") or "")
            if (
                aname.startswith("MANIFEST-")
                and aname.endswith(".json.gz")
                and int(asset.get("size") or 0) > 0
            ):
                return (
                    str(rel_doc.get("tag_name") or ""),
                    str(rel_doc.get("published_at") or ""),
                    asset,
                )
    raise ValueError("В последних 10 релизах WPT не найден завершённый ассет MANIFEST-*.json.gz")


def _fetch_html5lib(
    external_dir: str,
    skip_if_exists: bool,
    timeout: int,
    logger: Any,
) -> Dict[str, Any]:
    bundle_dir = os.path.join(external_dir, "html5lib_tests")
    zip_path = os.path.join(bundle_dir, "html5lib-tests.zip")
    manifest_path = os.path.join(bundle_dir, "manifest.json")

    action = "downloaded"
    if skip_if_exists and os.path.isfile(zip_path) and os.path.getsize(zip_path) > 0:
        action = "skipped_existing"
        size_bytes = os.path.getsize(zip_path)
        sha256 = _sha256_file(zip_path)
    else:
        logger.to_both(f"[*] Скачивание html5lib-tests -> {_rel_posix(zip_path)}")
        size_bytes, sha256 = _download_stream_atomic(HTML5LIB_ZIP_URL, zip_path, timeout)

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        tok_count = sum(1 for n in names if "/tokenizer/" in n and n.endswith(".test"))
        enc_count = sum(1 for n in names if "/encoding/" in n and n.endswith(".dat"))
        if tok_count == 0:
            raise ValueError("В архиве html5lib-tests.zip не найдены tokenizer/*.test")

    manifest_doc = {
        "schema_version": "1.0.0",
        "bundle_id": "html5lib_tests",
        "source_url": HTML5LIB_ZIP_URL,
        "file": _rel_posix(zip_path),
        "size_bytes": size_bytes,
        "sha256": sha256,
        "members_count": len(names),
        "tokenizer_files_count": tok_count,
        "encoding_files_count": enc_count,
        "fetched_at": _utc_now_iso(),
        "action": action,
    }
    atomic_write_json(manifest_path, manifest_doc)
    return {
        "bundle_id": "html5lib_tests",
        "status": "ok",
        "action": action,
        "file": _rel_posix(zip_path),
        "manifest_file": _rel_posix(manifest_path),
        "size_mb": round(size_bytes / (1024.0 * 1024.0), 3),
        "sha256": sha256[:16],
        "detail": f"members={len(names)}, tok={tok_count}, enc={enc_count}",
    }


def _fetch_wpt_manifest(
    external_dir: str,
    skip_if_exists: bool,
    timeout: int,
    logger: Any,
) -> Dict[str, Any]:
    snap_dir = os.path.join(external_dir, "wpt_snapshots")
    pointer_path = os.path.join(snap_dir, "wpt_manifest_latest.json")

    if skip_if_exists and os.path.isfile(pointer_path):
        prev = read_json(pointer_path)
        prev_rel = str(prev.get("manifest_file") or "") if isinstance(prev, dict) else ""
        prev_abs = os.path.join(_ROOT_DIR, prev_rel) if prev_rel else ""
        if prev_abs and os.path.isfile(prev_abs) and os.path.getsize(prev_abs) > 0:
            size_bytes = os.path.getsize(prev_abs)
            sha256 = str(prev.get("sha256") or "") or _sha256_file(prev_abs)
            return {
                "bundle_id": "wpt_manifest",
                "status": "ok",
                "action": "skipped_existing",
                "file": _rel_posix(prev_abs),
                "manifest_file": _rel_posix(pointer_path),
                "size_mb": round(size_bytes / (1024.0 * 1024.0), 3),
                "sha256": sha256[:16],
                "detail": f"tag={prev.get('release_tag', '')}",
            }

    logger.to_both("[*] Запрос последних релизов WPT MANIFEST-*.json.gz (GitHub Releases)")
    releases = _http_get_json_list(WPT_RELEASES_LIST_API, timeout)
    release_tag, published_at, chosen_asset = _pick_latest_wpt_manifest_asset(releases)
    asset_name = str(chosen_asset["name"])
    commit_sha = _extract_manifest_sha(asset_name)
    dl_url = str(chosen_asset["browser_download_url"])
    dest_path = os.path.join(snap_dir, asset_name)

    if os.path.isfile(dest_path) and os.path.getsize(dest_path) > 0:
        action = "already_latest"
        size_bytes = os.path.getsize(dest_path)
        sha256 = _sha256_file(dest_path)
    else:
        logger.to_both(f"[*] Скачивание {asset_name} -> {_rel_posix(dest_path)}")
        size_bytes, sha256 = _download_stream_atomic(dl_url, dest_path, timeout)
        action = "downloaded"

    with gzip.open(dest_path, "rb") as gz_fh:
        head_bytes = gz_fh.read(64)
    if not head_bytes.lstrip().startswith(b"{"):
        raise ValueError(f"Повреждённый gzip/JSON в {dest_path}")

    pointer_doc = {
        "schema_version": "1.1.0",
        "bundle_id": "wpt_manifest",
        "release_tag": release_tag,
        "published_at": published_at,
        "commit_sha": commit_sha,
        "short_sha": commit_sha[:10],
        "asset_name": asset_name,
        "source_url": dl_url,
        "manifest_file": _rel_posix(dest_path),
        "size_bytes": size_bytes,
        "sha256": sha256,
        "fetched_at": _utc_now_iso(),
        "action": action,
    }
    atomic_write_json(pointer_path, pointer_doc)
    return {
        "bundle_id": "wpt_manifest",
        "status": "ok",
        "action": action,
        "file": _rel_posix(dest_path),
        "manifest_file": _rel_posix(pointer_path),
        "size_mb": round(size_bytes / (1024.0 * 1024.0), 3),
        "sha256": sha256[:16],
        "detail": f"tag={release_tag}, asset={asset_name}",
    }


def _fetch_webref_curated(
    external_dir: str,
    skip_if_exists: bool,
    timeout: int,
    logger: Any,
) -> Dict[str, Any]:
    bundle_dir = os.path.join(external_dir, "webref_curated")
    tar_path = os.path.join(bundle_dir, "webref-curated.tar.gz")
    manifest_path = os.path.join(bundle_dir, "manifest.json")

    action = "downloaded"
    if skip_if_exists and os.path.isfile(tar_path) and os.path.getsize(tar_path) > 0:
        action = "skipped_existing"
        size_bytes = os.path.getsize(tar_path)
        sha256 = _sha256_file(tar_path)
    else:
        logger.to_both(f"[*] Скачивание w3c/webref curated -> {_rel_posix(tar_path)}")
        size_bytes, sha256 = _download_stream_atomic(WEBREF_CURATED_URL, tar_path, timeout)

    has_ed_index = False
    members_count = 0
    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf:
            members_count += 1
            if member.name.endswith("/ed/index.json") or member.name == "ed/index.json":
                has_ed_index = True
    if not has_ed_index:
        raise ValueError("В архиве webref-curated.tar.gz не найден ed/index.json")

    manifest_doc = {
        "schema_version": "1.0.0",
        "bundle_id": "webref_curated",
        "source_url": WEBREF_CURATED_URL,
        "file": _rel_posix(tar_path),
        "size_bytes": size_bytes,
        "sha256": sha256,
        "members_count": members_count,
        "fetched_at": _utc_now_iso(),
        "action": action,
    }
    atomic_write_json(manifest_path, manifest_doc)
    return {
        "bundle_id": "webref_curated",
        "status": "ok",
        "action": action,
        "file": _rel_posix(tar_path),
        "manifest_file": _rel_posix(manifest_path),
        "size_mb": round(size_bytes / (1024.0 * 1024.0), 3),
        "sha256": sha256[:16],
        "detail": f"members={members_count}",
    }


def _fetch_mdn_bcd(
    external_dir: str,
    skip_if_exists: bool,
    timeout: int,
    logger: Any,
) -> Dict[str, Any]:
    bundle_dir = os.path.join(external_dir, "mdn_bcd")
    data_path = os.path.join(bundle_dir, "data.json")
    manifest_path = os.path.join(bundle_dir, "manifest.json")

    action = "downloaded"
    used_url = MDN_BCD_MIRRORS[0]
    if skip_if_exists and os.path.isfile(data_path) and os.path.getsize(data_path) > 0:
        action = "skipped_existing"
        size_bytes = os.path.getsize(data_path)
        sha256 = _sha256_file(data_path)
    else:
        last_exc: Optional[Exception] = None
        size_bytes = 0
        sha256 = ""
        for mirror_url in MDN_BCD_MIRRORS:
            try:
                logger.to_both(f"[*] Скачивание MDN BCD ({mirror_url}) -> {_rel_posix(data_path)}")
                size_bytes, sha256 = _download_stream_atomic(mirror_url, data_path, timeout)
                used_url = mirror_url
                last_exc = None
                break
            except (urllib.error.URLError, OSError, ValueError) as exc:
                logger.to_file(f"[WARN] Зеркало MDN недоступно ({mirror_url}): {exc}")
                last_exc = exc
        if last_exc is not None:
            raise last_exc

    doc = read_json(data_path)
    if not isinstance(doc, dict) or "__meta" not in doc:
        raise ValueError("Файл mdn_bcd/data.json не содержит секцию __meta")
    meta = doc.get("__meta") if isinstance(doc.get("__meta"), dict) else {}
    bcd_version = str(meta.get("version") or "")
    bcd_ts = str(meta.get("timestamp") or "")
    top_cats = sorted(k for k in doc.keys() if k != "__meta")

    manifest_doc = {
        "schema_version": "1.0.0",
        "bundle_id": "mdn_bcd",
        "source_url": used_url,
        "file": _rel_posix(data_path),
        "size_bytes": size_bytes,
        "sha256": sha256,
        "bcd_version": bcd_version,
        "bcd_timestamp": bcd_ts,
        "top_categories_count": len(top_cats),
        "top_categories": top_cats,
        "fetched_at": _utc_now_iso(),
        "action": action,
    }
    atomic_write_json(manifest_path, manifest_doc)
    return {
        "bundle_id": "mdn_bcd",
        "status": "ok",
        "action": action,
        "file": _rel_posix(data_path),
        "manifest_file": _rel_posix(manifest_path),
        "size_mb": round(size_bytes / (1024.0 * 1024.0), 3),
        "sha256": sha256[:16],
        "detail": f"v{bcd_version} ({bcd_ts}), cats={len(top_cats)}",
    }


class FetchExternalBundlesAutomaton(BaseAutomaton):
    NAME = "fetch_external_bundles"
    DESCRIPTION = "Единый загрузчик внешних бандлов (html5lib, WPT MANIFEST, webref curated, MDN BCD) в fetchers/external/"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--only",
            choices=("all", "html5lib", "wpt_manifest", "webref_curated", "mdn"),
            default="all",
            help="Какой бандл загружать (по умолчанию all)",
        )
        self.parser.add_argument(
            "--external-dir",
            default=os.path.join(_SCRIPT_DIR, "external"),
            help="Корневая папка внешних материалов (по умолчанию fetchers/external)",
        )
        self.parser.add_argument(
            "--skip-if-exists",
            action="store_true",
            help="Не перекачивать бандлы, если актуальные файлы уже есть на диске",
        )
        self.parser.add_argument(
            "--timeout",
            type=int,
            default=180,
            help="Таймаут HTTP-запросов в секундах (по умолчанию 180)",
        )

    def validate_inputs(self) -> None:
        self.external_dir = os.path.abspath(self.args.external_dir)
        os.makedirs(self.external_dir, exist_ok=True)
        if self.args.timeout <= 0:
            self.logger.to_both("[ERROR] --timeout должен быть > 0")
            sys.exit(1)

    def process(self) -> Dict[str, Any]:
        targets = (
            ("html5lib", "wpt_manifest", "webref_curated", "mdn")
            if self.args.only == "all"
            else (self.args.only,)
        )
        handlers = {
            "html5lib": _fetch_html5lib,
            "wpt_manifest": _fetch_wpt_manifest,
            "webref_curated": _fetch_webref_curated,
            "mdn": _fetch_mdn_bcd,
        }

        bundles: List[Dict[str, Any]] = []
        errors: List[Dict[str, str]] = []

        for key in targets:
            fn = handlers[key]
            try:
                rec = fn(self.external_dir, self.args.skip_if_exists, self.args.timeout, self.logger)
                bundles.append(rec)
                self.logger.to_both(
                    f"[OK] {rec['bundle_id']}: {rec['action']} | {rec['size_mb']} MB | {rec['detail']}"
                )
            except Exception as exc:
                msg = f"{type(exc).__name__}: {exc}"
                self.logger.to_both(f"[ERROR] {key}: {msg}")
                errors.append({"bundle_id": key, "error": msg})
                bundles.append({
                    "bundle_id": key,
                    "status": "error",
                    "action": "failed",
                    "file": "",
                    "manifest_file": "",
                    "size_mb": 0.0,
                    "sha256": "",
                    "detail": msg,
                })

        downloaded_count = sum(1 for b in bundles if b["action"] == "downloaded")
        skipped_count = sum(1 for b in bundles if b["action"] in ("skipped_existing", "already_latest"))

        report = self.create_markdown_report("Загрузка внешних бандлов (fetchers/external/)")
        report.kv([
            ("Цели", ", ".join(targets)),
            ("Папка назначения", _rel_posix(self.external_dir)),
            ("Скачано", downloaded_count),
            ("Пропущено/актуально", skipped_count),
            ("Ошибок", len(errors)),
        ])
        report.table(
            bundles,
            [
                ("bundle_id", "Бандл", "l", None),
                ("status", "Статус", "l", None),
                ("action", "Действие", "l", None),
                ("size_mb", "MB", "r", None),
                ("file", "Файл", "l", None),
                ("detail", "Детали", "l", None),
            ],
        )
        md_path = report.save()
        self.logger.to_both(f"[OK] Отчёт: {_rel_posix(md_path)}")

        if errors:
            self.logger.to_both(f"[FAIL] Завершено с ошибками: {len(errors)}")

        return {
            "external_dir": _rel_posix(self.external_dir),
            "downloaded_count": downloaded_count,
            "skipped_count": skipped_count,
            "errors_count": len(errors),
            "bundles_count": len(bundles),
            "bundles": bundles,
            "errors": errors,
        }


if __name__ == "__main__":
    FetchExternalBundlesAutomaton().run()
