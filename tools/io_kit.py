#!/usr/bin/env python3
"""Рекомендованные stdlib-хелперы JSON/JSONL I/O и поиска _XX-артефактов для новых автоматов."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple, Union

PathLike = Union[str, os.PathLike]
_MISSING: Any = object()
_ARTIFACT_INDEX_RE = re.compile(r"_(\d+)$")


def read_json(path: PathLike, default: Any = _MISSING) -> Any:
    """Читает JSON (UTF-8). Если файла нет и передан default — возвращает default, иначе FileNotFoundError."""
    p = Path(path)
    if not p.is_file():
        if default is not _MISSING:
            return default
        raise FileNotFoundError(f"JSON file not found: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def atomic_write_json(
    path: PathLike,
    data: Any,
    *,
    indent: Optional[int] = 2,
    compact: bool = False,
    ensure_ascii: bool = False,
) -> Path:
    """Атомарно записывает JSON (UTF-8) через временный файл *.tmp + os.replace."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
    separators: Optional[Tuple[str, str]] = (",", ":") if compact else None
    eff_indent = None if compact else indent
    payload = json.dumps(
        data,
        ensure_ascii=ensure_ascii,
        indent=eff_indent,
        separators=separators,
    )
    tmp.write_text(payload + "\n", encoding="utf-8")
    os.replace(str(tmp), str(p))
    return p


def iter_jsonl(path: PathLike, *, skip_blank: bool = True) -> Iterator[Any]:
    """Потоково читает JSONL (UTF-8) без загрузки всего файла в память."""
    p = Path(path)
    with p.open("r", encoding="utf-8") as fh:
        for line_no, raw in enumerate(fh, start=1):
            stripped = raw.strip()
            if not stripped:
                if skip_blank:
                    continue
                raise ValueError(f"Empty JSONL line at {p}:{line_no}")
            yield json.loads(stripped)


def read_jsonl(path: PathLike, default: Any = _MISSING) -> List[Any]:
    """Читает весь JSONL в список. Если файла нет и передан default — возвращает default."""
    p = Path(path)
    if not p.is_file():
        if default is not _MISSING:
            return default
        raise FileNotFoundError(f"JSONL file not found: {p}")
    return list(iter_jsonl(p))


def append_jsonl(path: PathLike, record: Any, *, ensure_ascii: bool = False) -> Path:
    """Дозаписывает одну JSON-запись в конец JSONL-файла (UTF-8)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=ensure_ascii, separators=(",", ":"))
    with p.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return p


def atomic_write_jsonl(
    path: PathLike,
    records: Iterable[Any],
    *,
    ensure_ascii: bool = False,
) -> Path:
    """Атомарно записывает последовательность записей в JSONL (UTF-8) через *.tmp + os.replace."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
    with tmp.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=ensure_ascii, separators=(",", ":")) + "\n")
    os.replace(str(tmp), str(p))
    return p


def load_workspace_config(root: PathLike = ".") -> Dict[str, Any]:
    """Загружает workspace_config.json из корня воркспейса (или {} если файла нет)."""
    data = read_json(Path(root) / "workspace_config.json", default={})
    return data if isinstance(data, dict) else {}


def discover_latest_artifact(
    directory: PathLike,
    prefix: str,
    ext: str = ".json",
) -> Optional[Path]:
    """Находит последний по числовому суффиксу _XX артефакт {prefix}_XX{ext} в директории."""
    base = Path(directory)
    if not base.is_dir():
        return None
    norm_ext = ext if ext.startswith(".") else f".{ext}"
    best_num = -1
    best_path: Optional[Path] = None
    for entry in base.iterdir():
        if not entry.is_file() or not entry.name.endswith(norm_ext):
            continue
        stem = entry.name[: -len(norm_ext)]
        if not stem.startswith(prefix + "_"):
            continue
        match = _ARTIFACT_INDEX_RE.search(stem)
        if not match:
            continue
        num = int(match.group(1))
        if num > best_num:
            best_num = num
            best_path = entry
    return best_path
