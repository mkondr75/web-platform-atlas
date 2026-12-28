#!/usr/bin/env python3
"""
fetch_wpt_snapshot.py — потоковый загрузчик датированных .tar.gz-снапшотов WPT
без использования git и без распаковки десятков тысяч мелких файлов на NTFS.

Режимы работы:
1. GitHub stream (по умолчанию):
   - 1 GET в GitHub API за точным commit_sha и commit_date ветки master (или --ref);
   - 1 потоковый HTTP-запрос codeload.github.com/web-platform-tests/wpt/tar.gz/<sha>
     в режиме tarfile 'r|gz';
   - фильтрация на лету строго по wpt.test_paths / exclude_paths из master_downloads.json
     (только repository == https://github.com/web-platform-tests/wpt) или --paths;
   - атомарная запись в:
       fetchers/external/wpt_snapshots/<YYYY-MM-DD>/wpt-slice-<YYYY-MM-DD>-<shortsha>.tar.gz
       fetchers/external/wpt_snapshots/<YYYY-MM-DD>/wpt_manifest.json
       fetchers/external/wpt_snapshots/latest.json
2. Офлайн-перепаковка (--from-local <dir>):
   - упаковка существующего локального каталога (например fetchers/external/wpt)
     в тот же датированный .tar.gz формат без сети.
"""

from __future__ import annotations

import datetime
import gzip
import hashlib
import json
import os
import posixpath
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from typing import Any, Dict, List, Optional, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton
from io_kit import atomic_write_json, read_json

WPT_REPO_CANONICAL = "https://github.com/web-platform-tests/wpt"
WPT_COMMIT_API_TMPL = "https://api.github.com/repos/web-platform-tests/wpt/commits/{ref}"
WPT_TARBALL_URL_TMPL = "https://api.github.com/repos/web-platform-tests/wpt/tarball/{sha}"
USER_AGENT = "WebPlatformAtlas-WPT-Snapshot/1.0"


def _rel_posix(path: str) -> str:
    return os.path.relpath(os.path.abspath(path), _ROOT_DIR).replace("\\", "/")


def _normalize_wpt_path(raw: str) -> str:
    cleaned = posixpath.normpath(str(raw).replace("\\", "/").strip().strip("/"))
    if cleaned in ("", "."):
        return ""
    return cleaned


def _sha256_file(path: str) -> Tuple[str, int]:
    hasher = hashlib.sha256()
    total = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(262144)
            if not chunk:
                break
            total += len(chunk)
            hasher.update(chunk)
    return hasher.hexdigest(), total


def _match_wpt_rel_path(
    rel_path: str,
    included_paths: Tuple[str, ...],
    excluded_paths: Tuple[str, ...],
) -> str:
    """Возвращает совпавший каталог из included_paths или '' если путь не подходит / исключён."""
    for ex in excluded_paths:
        if rel_path == ex or rel_path.startswith(ex + "/"):
            return ""
    for inc in included_paths:
        if rel_path == inc or rel_path.startswith(inc + "/"):
            return inc
    return ""


def _github_headers(accept: str = "application/vnd.github+json") -> Dict[str, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": accept,
    }
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _resolve_github_commit(ref: str, timeout: int) -> Tuple[str, str]:
    """Получает точный (commit_sha, commit_date_iso) через GitHub REST API (1 GET)."""
    url = WPT_COMMIT_API_TMPL.format(ref=ref)
    req = urllib.request.Request(url, headers=_github_headers())
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    sha = str(payload.get("sha", "")).strip()
    commit_obj = payload.get("commit") or {}
    committer = commit_obj.get("committer") or commit_obj.get("author") or {}
    commit_date = str(committer.get("date", "")).strip()
    if not sha or len(sha) < 7:
        raise RuntimeError(f"GitHub API не вернул валидный commit SHA для ref={ref!r}")
    if not commit_date:
        commit_date = datetime.datetime.now(datetime.timezone.utc).isoformat()
    return sha, commit_date


def _collect_paths_from_manifest(
    manifest_path: str,
    specs_filter_csv: str,
) -> Tuple[List[str], List[str], List[str]]:
    """Собирает (included_paths, excluded_paths, specs_used) из master_downloads.json."""
    manifest = read_json(manifest_path)
    all_specs = manifest.get("specs") or {}
    if not isinstance(all_specs, dict) or not all_specs:
        raise RuntimeError(f"Манифест {manifest_path} не содержит секцию specs")

    if specs_filter_csv.strip():
        requested = [s.strip() for s in specs_filter_csv.split(",") if s.strip()]
        unknown = [s for s in requested if s not in all_specs]
        if unknown:
            raise RuntimeError(f"Неизвестные spec_id в --specs: {', '.join(unknown)}")
        target_ids = requested
    else:
        target_ids = sorted(all_specs.keys())

    inc_set = set()
    exc_set = set()
    specs_used: List[str] = []

    for sid in target_ids:
        entry = all_specs[sid] or {}
        wpt_cfg = entry.get("wpt") or {}
        repo = str(wpt_cfg.get("repository", "")).strip().rstrip("/")
        if repo != WPT_REPO_CANONICAL:
            continue
        raw_inc = wpt_cfg.get("test_paths") or []
        raw_exc = wpt_cfg.get("exclude_paths") or []
        added_any = False
        for p in raw_inc:
            norm = _normalize_wpt_path(p)
            if norm:
                inc_set.add(norm)
                added_any = True
        for p in raw_exc:
            norm = _normalize_wpt_path(p)
            if norm:
                exc_set.add(norm)
        if added_any:
            specs_used.append(sid)

    # Общие референсы, ассеты, шрифты (Ahem) и базовые CSS-сьюты ядра
    if any(p == "css" or p.startswith("css/") for p in inc_set):
        for extra_dir in (
            "css/reference",
            "css/support",
            "css/css-position",
            "css/css-tables",
            "css/css-backgrounds",
            "images",
            "resources",
            "fonts",
            "common",
        ):
            inc_set.add(extra_dir)

    # Сортируем более глубокие пути раньше (чтобы html/syntax/parsing матчился точнее html)
    included_sorted = sorted(inc_set, key=lambda x: (-x.count("/"), x))
    excluded_sorted = sorted(exc_set)
    return included_sorted, excluded_sorted, specs_used


def _stream_github_tar_to_slice(
    tarball_url: str,
    tmp_tar_path: str,
    included_paths: Tuple[str, ...],
    excluded_paths: Tuple[str, ...],
    timeout: int,
    logger: Any,
) -> Dict[str, Any]:
    """Потоково читает tar.gz с GitHub codeload и пишет только отфильтрованные файлы в tmp_tar_path."""
    per_path_files: Dict[str, int] = {p: 0 for p in included_paths}
    per_path_bytes: Dict[str, int] = {p: 0 for p in included_paths}
    stream_members_seen = 0
    files_packed = 0
    skipped_members = 0
    uncompressed_bytes = 0

    req = urllib.request.Request(tarball_url, headers=_github_headers())
    os.makedirs(os.path.dirname(tmp_tar_path), exist_ok=True)

    with urllib.request.urlopen(req, timeout=timeout) as resp:
        with tarfile.open(fileobj=resp, mode="r|gz") as src_tar:
            with tarfile.open(tmp_tar_path, mode="w:gz", compresslevel=6) as dst_tar:
                for member in src_tar:
                    stream_members_seen += 1
                    if stream_members_seen % 25000 == 0:
                        logger.to_both(
                            f"    ... просмотрено {stream_members_seen:,} записей потока, "
                            f"упаковано {files_packed:,} файлов ({uncompressed_bytes / (1024 * 1024):.1f} МБ raw)"
                        )
                    if not member.isfile():
                        skipped_members += 1
                        continue
                    norm_name = posixpath.normpath(member.name).lstrip("/")
                    slash_idx = norm_name.find("/")
                    if slash_idx < 0:
                        skipped_members += 1
                        continue
                    rel_path = norm_name[slash_idx + 1 :]
                    matched_inc = _match_wpt_rel_path(rel_path, included_paths, excluded_paths)
                    if not matched_inc:
                        skipped_members += 1
                        continue

                    fobj = src_tar.extractfile(member)
                    if fobj is None:
                        skipped_members += 1
                        continue

                    out_info = tarfile.TarInfo(name=f"wpt/{rel_path}")
                    out_info.size = member.size
                    out_info.mtime = member.mtime
                    out_info.mode = 0o644
                    dst_tar.addfile(out_info, fobj)

                    files_packed += 1
                    uncompressed_bytes += member.size
                    per_path_files[matched_inc] += 1
                    per_path_bytes[matched_inc] += member.size

    return {
        "stream_members_seen": stream_members_seen,
        "files_packed_count": files_packed,
        "skipped_members_count": skipped_members,
        "uncompressed_bytes": uncompressed_bytes,
        "per_path_files": per_path_files,
        "per_path_bytes": per_path_bytes,
    }

def _remove_readonly(func: Any, path: str, _exc_info: Any) -> None:
    """Снимает атрибут read-only с pack-файлов git на Windows при удалении временного bare-репо."""
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _is_hex_sha(value: str) -> bool:
    """Проверяет, является ли строка 40-символьным hex SHA-1 (без regex)."""
    s = value.strip().lower()
    if len(s) != 40:
        return False
    hex_chars = "0123456789abcdef"
    return all(ch in hex_chars for ch in s)


def _run_git_cmd(
    git_exe: str,
    args: List[str],
    timeout: int,
) -> str:
    """Запускает git-команду в fail-fast режиме и возвращает stdout."""
    proc = subprocess.run(
        [git_exe] + args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"git {' '.join(args[:4])} failed (rc={proc.returncode}): {err_msg}")
    return proc.stdout.strip()


def _git_ls_remote_sha(git_exe: str, repo_url: str, ref: str, timeout: int) -> str:
    """Узнаёт commit SHA ветки или тега через git ls-remote за <1 сек без GitHub API rate-limit."""
    if _is_hex_sha(ref):
        return ref.strip().lower()
    patterns = [ref] if ref.startswith("refs/") else [f"refs/heads/{ref}", f"refs/tags/{ref}", f"refs/tags/{ref}^{{}}"]
    out = _run_git_cmd(git_exe, ["ls-remote", repo_url] + patterns, timeout=min(timeout, 60))
    peeled = ""
    direct = ""
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and _is_hex_sha(parts[0]):
            if parts[1].endswith("^{}"):
                peeled = parts[0].lower()
            elif not direct:
                direct = parts[0].lower()
    resolved = peeled or direct
    if resolved:
        return resolved
    raise RuntimeError(f"git ls-remote не вернул SHA для ветки/тега '{ref}' в {repo_url}")


def _fetch_via_git_bare_archive(
    git_exe: str,
    repo_url: str,
    ref: str,
    work_bare_dir: str,
    tmp_tar_path: str,
    included_paths: Tuple[str, ...],
    excluded_paths: Tuple[str, ...],
    timeout: int,
    logger: Any,
    tmp_full_zip_path: str = "",
) -> Dict[str, Any]:
    """Снимает срез .tar.gz (и опционально полный .zip) WPT через временный bare depth=1 клон."""
    if os.path.exists(work_bare_dir):
        shutil.rmtree(work_bare_dir, onerror=_remove_readonly)
    os.makedirs(os.path.dirname(work_bare_dir), exist_ok=True)
    os.makedirs(os.path.dirname(tmp_tar_path), exist_ok=True)

    per_path_files: Dict[str, int] = {p: 0 for p in included_paths}
    per_path_bytes: Dict[str, int] = {p: 0 for p in included_paths}
    stream_members_seen = 0
    files_packed = 0
    skipped_members = 0
    uncompressed_bytes = 0
    full_files_count = 0

    try:
        logger.to_both(f"[*] git init --bare + fetch --depth=1 {ref} (без рабочей директории)...")
        _run_git_cmd(git_exe, ["init", "--bare", work_bare_dir], timeout=60)
        _run_git_cmd(
            git_exe,
            ["--git-dir", work_bare_dir, "fetch", "--depth=1", repo_url, ref],
            timeout=timeout,
        )
        target_rev = "FETCH_HEAD"

        commit_sha = _run_git_cmd(git_exe, ["--git-dir", work_bare_dir, "rev-parse", target_rev], timeout=30)
        commit_date = _run_git_cmd(
            git_exe,
            ["--git-dir", work_bare_dir, "show", "-s", "--format=%cI", commit_sha],
            timeout=30,
        )
        logger.to_both(f"[*] Bare-клон готов: {commit_sha[:10]} ({commit_date}). Проверка {len(included_paths)} путей...")

        if tmp_full_zip_path:
            os.makedirs(os.path.dirname(tmp_full_zip_path), exist_ok=True)
            logger.to_both(f"[*] Упаковка полного WPT .zip через git archive --format=zip ({commit_sha[:10]})...")
            _run_git_cmd(
                git_exe,
                [
                    "--git-dir",
                    work_bare_dir,
                    "archive",
                    "--format=zip",
                    "--prefix=wpt/",
                    "-o",
                    tmp_full_zip_path,
                    commit_sha,
                ],
                timeout=timeout,
            )
            with zipfile.ZipFile(tmp_full_zip_path, "r") as zf:
                full_files_count = sum(1 for info in zf.infolist() if not info.is_dir())
            logger.to_both(f"[*] Полный .zip собран: {full_files_count:,} файлов.")

        # Узнаём какие из целевых каталогов реально существуют в дереве (git archive падает на отсутствующих)
        ls_out = _run_git_cmd(
            git_exe,
            ["--git-dir", work_bare_dir, "ls-tree", "-d", "--name-only", commit_sha, "--"] + list(included_paths),
            timeout=60,
        )
        existing_paths = sorted({line.strip().strip("/") for line in ls_out.splitlines() if line.strip()})
        if not existing_paths:
            raise RuntimeError("Ни один из целевых WPT-каталогов не найден в дереве коммита.")
        logger.to_both(
            f"[*] Существующих каталогов в WPT: {len(existing_paths)}/{len(included_paths)}. "
            f"Потоковый git archive -> RAM -> .tar.gz..."
        )

        archive_cmd = [
            git_exe,
            "--git-dir",
            work_bare_dir,
            "archive",
            "--format=tar",
            commit_sha,
            "--",
        ] + existing_paths

        proc = subprocess.Popen(
            archive_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if proc.stdout is None or proc.stderr is None:
            raise RuntimeError("Не удалось открыть stdout/stderr pipe для git archive.")

        with tarfile.open(fileobj=proc.stdout, mode="r|") as src_tar:
            with tarfile.open(tmp_tar_path, mode="w:gz", compresslevel=6) as dst_tar:
                for member in src_tar:
                    stream_members_seen += 1
                    if stream_members_seen % 15000 == 0:
                        logger.to_both(
                            f"    ... git archive: {stream_members_seen:,} записей, "
                            f"упаковано {files_packed:,} файлов ({uncompressed_bytes / (1024 * 1024):.1f} МБ raw)"
                        )
                    if not member.isfile():
                        skipped_members += 1
                        continue
                    rel_path = posixpath.normpath(member.name).lstrip("/")
                    matched_inc = _match_wpt_rel_path(rel_path, included_paths, excluded_paths)
                    if not matched_inc:
                        skipped_members += 1
                        continue

                    fobj = src_tar.extractfile(member)
                    if fobj is None:
                        skipped_members += 1
                        continue

                    out_info = tarfile.TarInfo(name=f"wpt/{rel_path}")
                    out_info.size = member.size
                    out_info.mtime = member.mtime
                    out_info.mode = 0o644
                    dst_tar.addfile(out_info, fobj)

                    files_packed += 1
                    uncompressed_bytes += member.size
                    per_path_files[matched_inc] += 1
                    per_path_bytes[matched_inc] += member.size

        stderr_bytes = proc.stderr.read()
        rc = proc.wait(timeout=timeout)
        if rc != 0:
            err_txt = stderr_bytes.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"git archive завершился с кодом {rc}: {err_txt}")

        return {
            "commit_sha": commit_sha,
            "commit_date": commit_date,
            "stream_members_seen": stream_members_seen,
            "files_packed_count": files_packed,
            "skipped_members_count": skipped_members,
            "uncompressed_bytes": uncompressed_bytes,
            "full_files_count": full_files_count,
            "per_path_files": per_path_files,
            "per_path_bytes": per_path_bytes,
        }
    finally:
        if os.path.exists(work_bare_dir):
            shutil.rmtree(work_bare_dir, onerror=_remove_readonly)


def _pack_local_dir_to_slice(
    local_root: str,
    tmp_tar_path: str,
    included_paths: Tuple[str, ...],
    excluded_paths: Tuple[str, ...],
    logger: Any,
) -> Dict[str, Any]:
    """Упаковывает существующий локальный каталог WPT в тот же чистый .tar.gz-формат."""
    per_path_files: Dict[str, int] = {p: 0 for p in included_paths}
    per_path_bytes: Dict[str, int] = {p: 0 for p in included_paths}
    stream_members_seen = 0
    files_packed = 0
    skipped_members = 0
    uncompressed_bytes = 0

    seen_rel = set()
    sorted_inc = sorted(included_paths)
    os.makedirs(os.path.dirname(tmp_tar_path), exist_ok=True)
    with tarfile.open(tmp_tar_path, mode="w:gz", compresslevel=3) as dst_tar:
        for idx, inc in enumerate(sorted_inc, 1):
            abs_inc = os.path.join(local_root, *inc.split("/"))
            if not os.path.isdir(abs_inc):
                continue
            logger.to_both(f"    [{idx}/{len(sorted_inc)}] Упаковка {inc}...")
            for dirpath, dirnames, filenames in os.walk(abs_inc):
                dirnames.sort()
                filenames.sort()
                for fname in filenames:
                    stream_members_seen += 1
                    abs_f = os.path.join(dirpath, fname)
                    rel_path = os.path.relpath(abs_f, local_root).replace("\\", "/")
                    if rel_path in seen_rel:
                        skipped_members += 1
                        continue
                    matched_inc = _match_wpt_rel_path(rel_path, included_paths, excluded_paths)
                    if not matched_inc:
                        skipped_members += 1
                        continue
                    seen_rel.add(rel_path)
                    st = os.stat(abs_f)
                    out_info = tarfile.TarInfo(name=f"wpt/{rel_path}")
                    out_info.size = st.st_size
                    out_info.mtime = int(st.st_mtime)
                    out_info.mode = 0o644
                    with open(abs_f, "rb") as fh:
                        dst_tar.addfile(out_info, fh)
                    files_packed += 1
                    uncompressed_bytes += st.st_size
                    per_path_files[matched_inc] += 1
                    per_path_bytes[matched_inc] += st.st_size
                    if files_packed % 2000 == 0:
                        logger.to_both(
                            f"      ... {files_packed:,} файлов "
                            f"({uncompressed_bytes / (1024 * 1024):.1f} МБ raw)"
                        )

    return {
        "stream_members_seen": stream_members_seen,
        "files_packed_count": files_packed,
        "skipped_members_count": skipped_members,
        "uncompressed_bytes": uncompressed_bytes,
        "per_path_files": per_path_files,
        "per_path_bytes": per_path_bytes,
    }

def _extract_sha_from_manifest_name(path: str) -> str:
    base = os.path.basename(path)
    if base.startswith("MANIFEST-") and base.endswith(".json.gz"):
        mid = base[len("MANIFEST-"):-len(".json.gz")].strip().lower()
        if _is_hex_sha(mid):
            return mid
    return ""


def _extract_release_tag_from_zip_name(path: str) -> str:
    base = os.path.basename(path)
    low = base.lower()
    if low.endswith(".zip"):
        stem = base[:-4]
        if stem.startswith("wpt-"):
            return stem[4:]
        return stem
    return ""


def _detect_zip_root_prefix(zf: zipfile.ZipFile) -> str:
    first_seg = ""
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = info.filename.replace("\\", "/").lstrip("/")
        if "/" not in name:
            return ""
        seg = name.split("/", 1)[0]
        if not first_seg:
            first_seg = seg
        elif seg != first_seg:
            return ""
    return (first_seg + "/") if first_seg else ""


def _resolve_sync_manifest_ref(snapshots_dir: str) -> Tuple[str, str, str, str]:
    """Читает wpt_manifest_latest.json и возвращает (git_ref, commit_sha, release_tag, manifest_gz_rel)."""
    ptr_path = os.path.abspath(os.path.join(snapshots_dir, "wpt_manifest_latest.json"))
    if not os.path.isfile(ptr_path):
        raise RuntimeError(
            f"Для --sync-manifest не найден {ptr_path}. Сначала запустите fetch_external_bundles.py --only wpt_manifest."
        )
    doc = read_json(ptr_path)
    if not isinstance(doc, dict):
        raise RuntimeError(f"Повреждённый JSON-указатель: {ptr_path}")
    release_tag = str(doc.get("release_tag") or "").strip()
    manifest_rel = str(doc.get("manifest_file") or "").strip()
    commit_sha = str(doc.get("commit_sha") or "").strip().lower()
    if not _is_hex_sha(commit_sha):
        commit_sha = _extract_sha_from_manifest_name(manifest_rel)
    git_ref = release_tag or commit_sha
    if not git_ref:
        raise RuntimeError(f"В {ptr_path} не удалось извлечь release_tag или commit_sha")
    return git_ref, commit_sha, release_tag, manifest_rel


def _register_wpt_manifest_gz(
    src_gz: str,
    snap_dir: str,
    snapshots_dir: str,
    release_tag: str,
    commit_sha: str,
    fetched_at: str,
    logger: Any,
) -> Dict[str, Any]:
    """Валидирует MANIFEST-*.json.gz, укладывает в snap_dir и обновляет wpt_manifest_latest.json."""
    with gzip.open(src_gz, "rb") as gz_fh:
        head = gz_fh.read(64)
    if not head.lstrip().startswith(b"{"):
        raise ValueError(f"Повреждённый gzip/JSON в WPT MANIFEST: {src_gz}")

    os.makedirs(snap_dir, exist_ok=True)
    asset_name = os.path.basename(src_gz)
    dest_gz = os.path.abspath(os.path.join(snap_dir, asset_name))
    if os.path.abspath(src_gz) != dest_gz:
        tmp_gz = dest_gz + ".tmp"
        shutil.copyfile(src_gz, tmp_gz)
        os.replace(tmp_gz, dest_gz)
        logger.to_both(f"[*] Зарегистрирован WPT MANIFEST -> {_rel_posix(dest_gz)}")

    gz_sha256, gz_size = _sha256_file(dest_gz)
    eff_sha = commit_sha if _is_hex_sha(commit_sha) else _extract_sha_from_manifest_name(asset_name)
    ptr_path = os.path.abspath(os.path.join(snapshots_dir, "wpt_manifest_latest.json"))
    pointer_doc = {
        "schema_version": "1.1.0",
        "bundle_id": "wpt_manifest",
        "release_tag": release_tag,
        "published_at": fetched_at,
        "commit_sha": eff_sha,
        "short_sha": eff_sha[:10],
        "asset_name": asset_name,
        "source_url": _rel_posix(src_gz),
        "manifest_file": _rel_posix(dest_gz),
        "size_bytes": gz_size,
        "sha256": gz_sha256,
        "fetched_at": fetched_at,
        "action": "ingested_local",
    }
    atomic_write_json(ptr_path, pointer_doc)
    return pointer_doc


def _ingest_full_zip_archive(
    src_zip: str,
    tmp_full_zip_path: str,
    tmp_tar_path: str,
    included_paths: Tuple[str, ...],
    excluded_paths: Tuple[str, ...],
    logger: Any,
) -> Dict[str, Any]:
    """Инжестит локальный полный WPT .zip и за 1 проход строит компактный .tar.gz-срез без распаковки на NTFS."""
    os.makedirs(os.path.dirname(tmp_tar_path), exist_ok=True)
    os.makedirs(os.path.dirname(tmp_full_zip_path), exist_ok=True)

    per_path_files: Dict[str, int] = {p: 0 for p in included_paths}
    per_path_bytes: Dict[str, int] = {p: 0 for p in included_paths}
    stream_members_seen = 0
    files_packed = 0
    skipped_members = 0
    uncompressed_bytes = 0
    full_files_count = 0

    with zipfile.ZipFile(src_zip, "r") as zf:
        root_prefix = _detect_zip_root_prefix(zf)
        infos = zf.infolist()
        logger.to_both(
            f"[*] Инжест полного .zip ({len(infos):,} записей, prefix='{root_prefix}') -> сборка среза .tar.gz..."
        )
        with tarfile.open(tmp_tar_path, mode="w:gz", compresslevel=6) as dst_tar:
            for info in infos:
                if info.is_dir():
                    continue
                full_files_count += 1
                stream_members_seen += 1
                if stream_members_seen % 25000 == 0:
                    logger.to_both(
                        f"    ... zip->slice: {stream_members_seen:,} файлов, "
                        f"в срезе {files_packed:,} ({uncompressed_bytes / (1024 * 1024):.1f} МБ raw)"
                    )
                norm = info.filename.replace("\\", "/").lstrip("/")
                if root_prefix and norm.startswith(root_prefix):
                    rel_path = norm[len(root_prefix):]
                else:
                    rel_path = norm
                rel_path = posixpath.normpath(rel_path).lstrip("/")
                matched_inc = _match_wpt_rel_path(rel_path, included_paths, excluded_paths)
                if not matched_inc:
                    skipped_members += 1
                    continue

                with zf.open(info, "r") as fobj:
                    out_info = tarfile.TarInfo(name=f"wpt/{rel_path}")
                    out_info.size = info.file_size
                    out_info.mode = 0o644
                    dst_tar.addfile(out_info, fobj)

                files_packed += 1
                uncompressed_bytes += info.file_size
                per_path_files[matched_inc] += 1
                per_path_bytes[matched_inc] += info.file_size

    shutil.copyfile(src_zip, tmp_full_zip_path)
    return {
        "stream_members_seen": stream_members_seen,
        "files_packed_count": files_packed,
        "skipped_members_count": skipped_members,
        "uncompressed_bytes": uncompressed_bytes,
        "full_files_count": full_files_count,
        "per_path_files": per_path_files,
        "per_path_bytes": per_path_bytes,
    }


class FetchWptSnapshotAutomaton(BaseAutomaton):
    NAME = "fetch_wpt_snapshot"
    DESCRIPTION = "Потоковый загрузчик датированных .tar.gz-снапшотов WPT без git и россыпи файлов"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "-m", "--manifest",
            default=os.path.join(_SCRIPT_DIR, "downloads", "master_downloads.json"),
            help="Путь к fetchers/downloads/master_downloads.json",
        )
        self.parser.add_argument(
            "--snapshots-dir",
            default=os.path.join(_SCRIPT_DIR, "external", "wpt_snapshots"),
            help="Корневая папка датированных снапшотов WPT",
        )
        self.parser.add_argument(
            "-s", "--specs",
            default="",
            help="Опциональный фильтр spec_id через запятую (например whatwg-html,whatwg-dom)",
        )
        self.parser.add_argument(
            "--paths",
            default="",
            help="Явный список WPT-каталогов через запятую (переопределяет --manifest)",
        )
        self.parser.add_argument(
            "--ref",
            default="master",
            help="Ветка или commit SHA в web-platform-tests/wpt (по умолчанию master)",
        )
        self.parser.add_argument(
            "--from-local",
            default="",
            help="Офлайн-режим: перепаковать локальный каталог WPT в датированный .tar.gz без сети",
        )
        self.parser.add_argument(
            "--from-archive",
            default="",
            help="Офлайн-инжест локального полного WPT .zip в fetchers/external/wpt_snapshots/<date>/ + сборка среза .tar.gz",
        )
        self.parser.add_argument(
            "--wpt-manifest",
            default="",
            help="Опциональный локальный MANIFEST-*.json.gz для регистрации вместе с --from-archive в wpt_manifest_latest.json",
        )
        self.parser.add_argument(
            "--full",
            action="store_true",
            help="В режиме git_bare также собрать полный WPT .zip (archive_file в latest.json) помимо компактного среза .tar.gz",
        )
        self.parser.add_argument(
            "--sync-manifest",
            action="store_true",
            help="Привязать --ref автоматически к release_tag/commit_sha из wpt_manifest_latest.json (полная синхронность MANIFEST и архива)",
        )
        self.parser.add_argument(
            "--date-stamp",
            default="",
            help="Опциональный оверрайд даты YYYY-MM-DD для папки снапшота",
        )
        self.parser.add_argument(
            "--transport",
            choices=["git_bare", "codeload"],
            default="git_bare",
            help="Транспорт загрузки с GitHub: git_bare (bare depth=1 + git archive в RAM, по умолчанию) или codeload (tar.gz HTTP)",
        )
        self.parser.add_argument(
            "--timeout",
            type=int,
            default=600,
            help="Таймаут сетевых операций (секунды, по умолчанию 600)",
        )
        self.parser.add_argument(
            "--overwrite",
            action="store_true",
            help="Перезаписать существующий архив снапшота за эту дату и commit_sha",
        )

    def validate_inputs(self) -> None:
        self.manifest_path = ""
        if not self.args.paths.strip():
            self.manifest_path = self.fail_fast_file(self.args.manifest, "master_downloads.json")
        self.local_dir = ""
        if self.args.from_local.strip():
            self.local_dir = self.fail_fast_dir(self.args.from_local, "Локальный каталог WPT")
        self.from_archive = ""
        if self.args.from_archive.strip():
            self.from_archive = self.fail_fast_file(self.args.from_archive, "Локальный полный WPT .zip")
        self.wpt_manifest_gz = ""
        if self.args.wpt_manifest.strip():
            self.wpt_manifest_gz = self.fail_fast_file(self.args.wpt_manifest, "Локальный WPT MANIFEST.json.gz")

    def _try_reuse_latest(
        self,
        latest_out_path: str,
        remote_sha: str,
        want_full: bool,
        source_mode: str,
        date_stamp: str,
        commit_date: str,
        fetched_at: str,
        t0: float,
    ) -> Optional[Dict[str, Any]]:
        if self.args.overwrite or not os.path.isfile(latest_out_path):
            return None
        latest_prev = read_json(latest_out_path)
        prev_tar_rel = str(latest_prev.get("tar_file") or "")
        prev_man_rel = str(latest_prev.get("manifest_file") or "")
        prev_arc_rel = str(latest_prev.get("archive_file") or "")
        prev_tar_abs = os.path.join(_ROOT_DIR, prev_tar_rel) if prev_tar_rel else ""
        prev_man_abs = os.path.join(_ROOT_DIR, prev_man_rel) if prev_man_rel else ""
        prev_arc_abs = os.path.join(_ROOT_DIR, prev_arc_rel) if prev_arc_rel else ""
        if str(latest_prev.get("commit_sha") or "").lower() != remote_sha:
            return None
        if not (prev_tar_abs and os.path.isfile(prev_tar_abs) and prev_man_abs and os.path.isfile(prev_man_abs)):
            return None
        if want_full and not (prev_arc_abs and os.path.isfile(prev_arc_abs)):
            return None

        short_sha = remote_sha[:10]
        self.logger.to_both(
            f"[*] Снапшот для commit {short_sha} уже актуален: {prev_arc_rel or prev_tar_rel} (переиспользуем; --overwrite для перезаписи)"
        )
        existing_manifest = read_json(prev_man_abs)
        tar_sha256, tar_size_bytes = _sha256_file(prev_tar_abs)
        return {
            "status": "reused_existing",
            "source_mode": source_mode,
            "date_stamp": str(existing_manifest.get("date_stamp") or date_stamp),
            "commit_sha": remote_sha,
            "short_sha": short_sha,
            "commit_date": str(existing_manifest.get("commit_date") or commit_date),
            "fetched_at": fetched_at,
            "archive_file": prev_arc_rel,
            "tar_file": prev_tar_rel,
            "tar_sha256": tar_sha256,
            "tar_size_bytes": tar_size_bytes,
            "tar_size_mb": round(tar_size_bytes / (1024 * 1024), 2),
            "manifest_file": prev_man_rel,
            "latest_file": _rel_posix(latest_out_path),
            "files_packed_count": int(existing_manifest.get("files_packed_count", 0)),
            "uncompressed_bytes": int(existing_manifest.get("uncompressed_bytes", 0)),
            "specs_included_count": len(existing_manifest.get("specs_included") or []),
            "paths_summary_count": len(existing_manifest.get("paths_summary") or []),
            "paths_summary": existing_manifest.get("paths_summary") or [],
            "elapsed_seconds": round(time.time() - t0, 2),
        }

    def _resolve_source_plan(
        self,
        fetched_at: str,
        included_paths: Tuple[str, ...],
        excluded_paths: Tuple[str, ...],
        latest_out_path: str,
        t0: float,
    ) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        transport = str(self.args.transport or "git_bare").strip()
        want_full = bool(self.args.full or self.from_archive)
        release_tag = ""
        synced_manifest_rel = ""
        target_ref = str(self.args.ref or "master").strip()

        if self.from_archive:
            release_tag = _extract_release_tag_from_zip_name(self.from_archive)
            sha_from_man = _extract_sha_from_manifest_name(self.wpt_manifest_gz) if self.wpt_manifest_gz else ""
            commit_sha = sha_from_man or release_tag or "local"
            short_sha = commit_sha[:10]
            date_stamp = self.args.date_stamp.strip() or fetched_at[:10]
            self.logger.to_both(
                f"[*] Офлайн-инжест полного WPT .zip ({_rel_posix(self.from_archive)}) | rev={short_sha} | tag={release_tag}"
            )
            return {
                "source_mode": "local_zip_ingest",
                "transport": "local_zip",
                "want_full": True,
                "git_exe": "",
                "target_ref": target_ref,
                "release_tag": release_tag,
                "synced_manifest_rel": "",
                "commit_sha": commit_sha,
                "short_sha": short_sha,
                "commit_date": fetched_at,
                "date_stamp": date_stamp,
                "tarball_url": _rel_posix(self.from_archive),
            }, None

        if self.local_dir:
            date_stamp = self.args.date_stamp.strip() or fetched_at[:10]
            self.logger.to_both(
                f"[*] Офлайн-упаковка локального WPT ({len(included_paths)} каталогов) из {_rel_posix(self.local_dir)}..."
            )
            return {
                "source_mode": "local_repack",
                "transport": "local_dir",
                "want_full": False,
                "git_exe": "",
                "target_ref": target_ref,
                "release_tag": "",
                "synced_manifest_rel": "",
                "commit_sha": "local",
                "short_sha": "local",
                "commit_date": fetched_at,
                "date_stamp": date_stamp,
                "tarball_url": _rel_posix(self.local_dir),
            }, None

        if self.args.sync_manifest:
            target_ref, man_sha, release_tag, synced_manifest_rel = _resolve_sync_manifest_ref(
                self.args.snapshots_dir
            )
            self.logger.to_both(
                f"[*] --sync-manifest: привязка к tag='{release_tag}' / sha='{man_sha[:10]}' (ref='{target_ref}')"
            )

        if transport == "git_bare":
            git_exe = shutil.which("git") or ""
            if not git_exe:
                raise RuntimeError("Исполняемый файл 'git' не найден в PATH (запускайте в MSYS2 UCRT64).")
            self.logger.to_both(
                f"[*] Проверка commit SHA через git ls-remote для {WPT_REPO_CANONICAL}@{target_ref}..."
            )
            remote_sha = _git_ls_remote_sha(git_exe, f"{WPT_REPO_CANONICAL}.git", target_ref, self.args.timeout)
            date_stamp = self.args.date_stamp.strip() or fetched_at[:10]
            reused = self._try_reuse_latest(
                latest_out_path, remote_sha, want_full, "git_bare_archive", date_stamp, fetched_at, fetched_at, t0
            )
            if reused is not None:
                return {}, reused
            self.logger.to_both(
                f"[*] Целевой commit: {remote_sha[:10]} | full_zip={want_full} | Каталогов среза: {len(included_paths)} "
                f"(исключений: {len(excluded_paths)})"
            )
            return {
                "source_mode": "git_bare_archive",
                "transport": "git_bare",
                "want_full": want_full,
                "git_exe": git_exe,
                "target_ref": target_ref,
                "release_tag": release_tag,
                "synced_manifest_rel": synced_manifest_rel,
                "commit_sha": remote_sha,
                "short_sha": remote_sha[:10],
                "commit_date": fetched_at,
                "date_stamp": date_stamp,
                "tarball_url": f"{WPT_REPO_CANONICAL}.git",
            }, None

        self.logger.to_both(f"[*] Запрос HEAD commit SHA для web-platform-tests/wpt@{target_ref}...")
        commit_sha, commit_date = _resolve_github_commit(target_ref, self.args.timeout)
        date_stamp = self.args.date_stamp.strip() or commit_date[:10]
        self.logger.to_both(
            f"[*] Commit: {commit_sha[:10]} ({commit_date}) | Каталогов: {len(included_paths)} "
            f"(исключений: {len(excluded_paths)})"
        )
        return {
            "source_mode": "github_tar_stream",
            "transport": "codeload",
            "want_full": False,
            "git_exe": "",
            "target_ref": target_ref,
            "release_tag": release_tag,
            "synced_manifest_rel": synced_manifest_rel,
            "commit_sha": commit_sha,
            "short_sha": commit_sha[:10],
            "commit_date": commit_date,
            "date_stamp": date_stamp,
            "tarball_url": WPT_TARBALL_URL_TMPL.format(sha=commit_sha),
        }, None

    def process(self) -> Dict[str, Any]:
        t0 = time.time()
        fetched_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")

        if self.args.paths.strip():
            inc_list = sorted(
                {_normalize_wpt_path(p) for p in self.args.paths.split(",") if _normalize_wpt_path(p)},
                key=lambda x: (-x.count("/"), x),
            )
            exc_list: List[str] = []
            specs_used: List[str] = []
        else:
            inc_list, exc_list, specs_used = _collect_paths_from_manifest(
                self.manifest_path,
                self.args.specs,
            )

        if not inc_list:
            raise RuntimeError("Список целевых WPT-каталогов пуст — нечего скачивать/упаковывать.")

        included_paths = tuple(inc_list)
        excluded_paths = tuple(exc_list)

        latest_out_path = os.path.abspath(os.path.join(self.args.snapshots_dir, "latest.json"))
        plan, reused = self._resolve_source_plan(
            fetched_at, included_paths, excluded_paths, latest_out_path, t0
        )
        if reused is not None:
            return reused

        source_mode = str(plan["source_mode"])
        transport = str(plan["transport"])
        want_full = bool(plan["want_full"])
        git_exe = str(plan["git_exe"])
        target_ref = str(plan["target_ref"])
        release_tag = str(plan["release_tag"])
        synced_manifest_rel = str(plan["synced_manifest_rel"])
        commit_sha = str(plan["commit_sha"])
        short_sha = str(plan["short_sha"])
        commit_date = str(plan["commit_date"])
        date_stamp = str(plan["date_stamp"])
        tarball_url = str(plan["tarball_url"])

        snap_dir = os.path.abspath(os.path.join(self.args.snapshots_dir, date_stamp))
        tar_filename = f"wpt-slice-{date_stamp}-{short_sha}.tar.gz"
        tar_path = os.path.join(snap_dir, tar_filename)
        full_zip_path = os.path.join(snap_dir, f"wpt-full-{date_stamp}-{short_sha}.zip") if want_full else ""
        manifest_out_path = os.path.join(snap_dir, "wpt_manifest.json")

        can_reuse_local = (
            os.path.isfile(tar_path)
            and os.path.isfile(manifest_out_path)
            and (not want_full or os.path.isfile(full_zip_path))
            and not self.args.overwrite
            and not self.from_archive
        )
        if can_reuse_local:
            self.logger.to_both(f"[*] Снапшот уже существует: {_rel_posix(tar_path)} (переиспользуем; --overwrite для перезаписи)")
            existing_manifest = read_json(manifest_out_path)
            tar_sha256, tar_size_bytes = _sha256_file(tar_path)
            return {
                "status": "reused_existing",
                "source_mode": source_mode,
                "date_stamp": date_stamp,
                "commit_sha": commit_sha,
                "short_sha": short_sha,
                "commit_date": commit_date,
                "fetched_at": fetched_at,
                "archive_file": _rel_posix(full_zip_path) if full_zip_path else "",
                "tar_file": _rel_posix(tar_path),
                "tar_sha256": tar_sha256,
                "tar_size_bytes": tar_size_bytes,
                "tar_size_mb": round(tar_size_bytes / (1024 * 1024), 2),
                "manifest_file": _rel_posix(manifest_out_path),
                "latest_file": _rel_posix(latest_out_path),
                "files_packed_count": int(existing_manifest.get("files_packed_count", 0)),
                "uncompressed_bytes": int(existing_manifest.get("uncompressed_bytes", 0)),
                "specs_included_count": len(existing_manifest.get("specs_included") or []),
                "paths_summary_count": len(existing_manifest.get("paths_summary") or []),
                "paths_summary": existing_manifest.get("paths_summary") or [],
                "elapsed_seconds": round(time.time() - t0, 2),
            }

        snaps_abs = os.path.abspath(self.args.snapshots_dir)
        tmp_tar_path = os.path.join(snaps_abs, f"_tmp_slice_{short_sha}.tar.gz.tmp")
        tmp_full_zip_path = os.path.join(snaps_abs, f"_tmp_full_{short_sha}.zip.tmp") if want_full else ""
        archive_sha256 = ""
        archive_size_bytes = 0
        archive_files_count = 0
        try:
            if transport == "local_zip":
                stats = _ingest_full_zip_archive(
                    self.from_archive,
                    tmp_full_zip_path,
                    tmp_tar_path,
                    included_paths,
                    excluded_paths,
                    self.logger,
                )
            elif transport == "local_dir":
                stats = _pack_local_dir_to_slice(
                    self.local_dir, tmp_tar_path, included_paths, excluded_paths, self.logger
                )
            elif transport == "git_bare":
                work_bare_dir = os.path.join(snaps_abs, f"_tmp_bare_{short_sha}")
                stats = _fetch_via_git_bare_archive(
                    git_exe,
                    tarball_url,
                    target_ref,
                    work_bare_dir,
                    tmp_tar_path,
                    included_paths,
                    excluded_paths,
                    self.args.timeout,
                    self.logger,
                    tmp_full_zip_path=tmp_full_zip_path,
                )
                commit_sha = str(stats["commit_sha"])
                commit_date = str(stats["commit_date"])
                short_sha = commit_sha[:10]
                date_stamp = self.args.date_stamp.strip() or commit_date[:10]
                snap_dir = os.path.abspath(os.path.join(self.args.snapshots_dir, date_stamp))
                os.makedirs(snap_dir, exist_ok=True)
                tar_path = os.path.join(snap_dir, f"wpt-slice-{date_stamp}-{short_sha}.tar.gz")
                full_zip_path = os.path.join(snap_dir, f"wpt-full-{date_stamp}-{short_sha}.zip") if want_full else ""
                manifest_out_path = os.path.join(snap_dir, "wpt_manifest.json")
            else:
                self.logger.to_both(f"[*] Потоковая загрузка и фильтрация tar.gz -> {_rel_posix(tar_path)}...")
                stats = _stream_github_tar_to_slice(
                    tarball_url,
                    tmp_tar_path,
                    included_paths,
                    excluded_paths,
                    self.args.timeout,
                    self.logger,
                )
            tar_sha256, tar_size_bytes = _sha256_file(tmp_tar_path)
            os.makedirs(snap_dir, exist_ok=True)
            os.replace(tmp_tar_path, tar_path)
            if want_full and tmp_full_zip_path and os.path.isfile(tmp_full_zip_path):
                archive_sha256, archive_size_bytes = _sha256_file(tmp_full_zip_path)
                archive_files_count = int(stats.get("full_files_count", 0))
                os.replace(tmp_full_zip_path, full_zip_path)
        except Exception:
            if os.path.exists(tmp_tar_path):
                os.remove(tmp_tar_path)
            if tmp_full_zip_path and os.path.exists(tmp_full_zip_path):
                os.remove(tmp_full_zip_path)
            raise

        if self.wpt_manifest_gz:
            man_ptr = _register_wpt_manifest_gz(
                self.wpt_manifest_gz,
                snap_dir,
                self.args.snapshots_dir,
                release_tag,
                commit_sha,
                fetched_at,
                self.logger,
            )
            synced_manifest_rel = str(man_ptr.get("manifest_file") or "")

        paths_summary: List[Dict[str, Any]] = []
        missing_paths_count = 0
        for p in sorted(included_paths):
            fc = stats["per_path_files"][p]
            fb = stats["per_path_bytes"][p]
            if fc == 0:
                missing_paths_count += 1
            paths_summary.append({
                "wpt_path": p,
                "files_count": fc,
                "uncompressed_bytes": fb,
            })

        archive_rel = _rel_posix(full_zip_path) if (want_full and full_zip_path and os.path.isfile(full_zip_path)) else ""
        snapshot_manifest = {
            "schema_version": "1.1.0",
            "repo_url": WPT_REPO_CANONICAL,
            "source_mode": source_mode,
            "date_stamp": date_stamp,
            "commit_sha": commit_sha,
            "short_sha": short_sha,
            "release_tag": release_tag,
            "commit_date": commit_date,
            "fetched_at": fetched_at,
            "archive_file": archive_rel,
            "archive_sha256": archive_sha256,
            "archive_size_bytes": archive_size_bytes,
            "archive_files_count": archive_files_count,
            "tar_file": _rel_posix(tar_path),
            "tar_sha256": tar_sha256,
            "tar_size_bytes": tar_size_bytes,
            "wpt_manifest_gz": synced_manifest_rel,
            "files_packed_count": stats["files_packed_count"],
            "uncompressed_bytes": stats["uncompressed_bytes"],
            "stream_members_seen": stats["stream_members_seen"],
            "skipped_members_count": stats["skipped_members_count"],
            "missing_paths_count": missing_paths_count,
            "specs_included_count": len(specs_used),
            "specs_included": specs_used,
            "excluded_paths_count": len(excluded_paths),
            "excluded_paths": list(excluded_paths),
            "paths_summary_count": len(paths_summary),
            "paths_summary": paths_summary,
        }
        atomic_write_json(manifest_out_path, snapshot_manifest)

        latest_pointer: Dict[str, Any] = {
            "schema_version": "1.1.0",
            "updated_at": fetched_at,
            "date_stamp": date_stamp,
            "commit_sha": commit_sha,
            "short_sha": short_sha,
            "release_tag": release_tag,
            "tar_file": _rel_posix(tar_path),
            "tar_sha256": tar_sha256,
            "tar_size_bytes": tar_size_bytes,
            "manifest_file": _rel_posix(manifest_out_path),
            "files_packed_count": stats["files_packed_count"],
        }
        if archive_rel:
            latest_pointer["archive_file"] = archive_rel
            latest_pointer["archive_sha256"] = archive_sha256
            latest_pointer["archive_size_bytes"] = archive_size_bytes
            latest_pointer["archive_files_count"] = archive_files_count
        if synced_manifest_rel:
            latest_pointer["wpt_manifest_gz"] = synced_manifest_rel
        atomic_write_json(latest_out_path, latest_pointer)

        elapsed = round(time.time() - t0, 2)
        full_note = (
            f" | full_zip={archive_rel} ({archive_files_count:,} files, {archive_size_bytes / (1024 * 1024):.2f} МБ)"
            if archive_rel
            else ""
        )
        self.logger.to_both(
            f"[+] Готово за {elapsed}s: {_rel_posix(tar_path)} "
            f"({stats['files_packed_count']:,} файлов, {tar_size_bytes / (1024 * 1024):.2f} МБ .tar.gz, "
            f"missing_paths={missing_paths_count}){full_note}"
        )

        md = self.create_markdown_report(f"WPT Snapshot Report — {date_stamp} ({short_sha})")
        md.h2("Сводка снапшота")
        md.kv([
            ("Режим", source_mode),
            ("Commit SHA", f"`{commit_sha}`"),
            ("Дата коммита", commit_date),
            ("Архив", f"`{_rel_posix(tar_path)}`"),
            ("Размер .tar.gz", f"{tar_size_bytes / (1024 * 1024):.2f} МБ (`{tar_size_bytes:,}` B)"),
            ("SHA-256", f"`{tar_sha256}`"),
            ("Упаковано файлов", f"{stats['files_packed_count']:,}"),
            ("Raw-объём", f"{stats['uncompressed_bytes'] / (1024 * 1024):.2f} МБ"),
            ("Просмотрено в потоке", f"{stats['stream_members_seen']:,}"),
            ("Пустых каталогов", str(missing_paths_count)),
            ("Время", f"{elapsed} s"),
        ])
        md.h2("Каталоги WPT в снапшоте")
        md.table(
            paths_summary,
            [
                ("wpt_path", "WPT каталог", "l", "`{}`"),
                ("files_count", "Файлов", "r", "{:,}"),
                ("uncompressed_bytes", "Raw байт", "r", "{:,}"),
            ],
        )
        md.save()

        return {
            "status": "ok",
            "source_mode": source_mode,
            "date_stamp": date_stamp,
            "commit_sha": commit_sha,
            "short_sha": short_sha,
            "release_tag": release_tag,
            "commit_date": commit_date,
            "fetched_at": fetched_at,
            "archive_file": archive_rel,
            "archive_sha256": archive_sha256,
            "archive_size_bytes": archive_size_bytes,
            "archive_files_count": archive_files_count,
            "tar_file": _rel_posix(tar_path),
            "tar_sha256": tar_sha256,
            "tar_size_bytes": tar_size_bytes,
            "tar_size_mb": round(tar_size_bytes / (1024 * 1024), 2),
            "manifest_file": _rel_posix(manifest_out_path),
            "wpt_manifest_gz": synced_manifest_rel,
            "latest_file": _rel_posix(latest_out_path),
            "files_packed_count": stats["files_packed_count"],
            "uncompressed_bytes": stats["uncompressed_bytes"],
            "stream_members_seen": stats["stream_members_seen"],
            "skipped_members_count": stats["skipped_members_count"],
            "missing_paths_count": missing_paths_count,
            "specs_included_count": len(specs_used),
            "specs_included": specs_used,
            "excluded_paths_count": len(excluded_paths),
            "excluded_paths": list(excluded_paths),
            "paths_summary_count": len(paths_summary),
            "paths_summary": paths_summary,
            "elapsed_seconds": elapsed,
        }


if __name__ == "__main__":
    FetchWptSnapshotAutomaton().run()
