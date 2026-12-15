"""
Служебное состояние проекта в ``.repoport/`` для переноса изменений
между машинами.

Сценарий: машина А выгружает контекст, машина Б восстанавливает из него
проект (``-r``), меняет его и выгружает новый контекст, машина А применяет
изменения (``-s``). Чтобы А понимала, что именно изменилось на Б, хранится:

- ``snapshots/<id>.json`` — снимок выгрузки: хеши исходного (незамаскированного)
  содержимого файлов и счётчики карты маскирования на момент выгрузки.
  Создаётся на каждой генерации контекста, остаётся только на этой машине.
  При ``-s`` снимок последнего diff с Б становится новой основой, а при ``-a``
  уточняется после подстановки значений;
- ``restore.json`` — на машине Б: идентификатор предыдущей выгрузки (``base``),
  актуальные baseline-файлы и их хеши. После генерации diff baseline сдвигается
  на его состояние. Старые touched-пути учитываются при первом запуске после
  обновления формата;
- ``pending.json`` — плейсхолдеры, ожидающие заполнения: созданные шаблоном
  при ``-r`` или пришедшие с Б при ``-s``. Команда ``-a`` подставляет только их,
  поэтому плейсхолдеры, написанные в исходниках буквально (примеры в
  документации), не заменяются;
- ``synced.json`` — идентификаторы контекстов, уже применённых через ``-s``,
  базовый снимок последнего ``-s`` и постоянное сопоставление новых
  плейсхолдеров Б и А для последовательных diff.

Идентификатор выгрузки вычисляется из замаскированного содержимого, поэтому
повторная генерация без изменений даёт тот же идентификатор и тот же файл.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from repoport.project.config import get_config_dir

STATE_FORMAT_VERSION = 1

SNAPSHOTS_DIR_NAME = "snapshots"
CONFLICTS_DIR_NAME = "conflicts"
RESTORE_FILE_NAME = "restore.json"
PENDING_FILE_NAME = "pending.json"
SYNCED_FILE_NAME = "synced.json"

ID_LENGTH = 12


class StateFormatError(Exception):
    """Служебный файл в ``.repoport/`` повреждён."""


@dataclass(frozen=True)
class Snapshot:
    """
    Снимок выгрузки.

    Attributes:
        context_id: идентификатор выгрузки.
        files: относительный путь → sha256 исходного содержимого.
        counters: счётчики карты маскирования на момент выгрузки.
    """

    context_id: str
    files: dict[str, str]
    counters: dict[str, int]


@dataclass(frozen=True)
class RestoreInfo:
    """
    Сведения о восстановлении проекта из контекста (на машине Б).

    Attributes:
        base: идентификатор предыдущей выгрузки (пустая строка, если контекст
            без идентификатора).
        files: файлы текущего baseline.
        hashes: SHA-256 содержимого файлов текущего baseline.
        touched_files: устаревшие пути накопительного diff, учитываемые при
            первой генерации после обновления и затем очищаемые.
    """

    base: str
    files: frozenset[str] = field(default_factory=frozenset)
    hashes: dict[str, str] = field(default_factory=dict)
    touched_files: frozenset[str] = field(default_factory=frozenset)


def sha256_text(text: str) -> str:
    """
    Считает sha256 текста в utf-8.

    Args:
        text: содержимое файла.

    Returns:
        str: шестнадцатеричный хеш.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    """
    Считает sha256 байтов.

    Args:
        data: содержимое файла.

    Returns:
        str: шестнадцатеричный хеш.
    """
    return hashlib.sha256(data).hexdigest()


def compute_context_id(files: list[tuple[str, str]]) -> str:
    """
    Вычисляет идентификатор выгрузки по замаскированному содержимому.

    Args:
        files: пары (относительный путь, замаскированный текст).

    Returns:
        str: первые 12 символов sha256.
    """
    digest = hashlib.sha256()
    for rel_path, text in files:
        digest.update(rel_path.encode("utf-8") + b"\0" + text.encode("utf-8") + b"\0")
    return digest.hexdigest()[:ID_LENGTH]


def compute_diff_id(
    base_id: str,
    files: list[tuple[str, str]],
    deleted_files: frozenset[str],
) -> str:
    """Возвращает 12-символьный идентификатор операций diff."""
    digest = hashlib.sha256()
    digest.update(b"diff\0")
    digest.update(base_id.encode("utf-8") + b"\0")
    for rel_path, text in files:
        digest.update(
            b"file\0" + rel_path.encode("utf-8") + b"\0"
            + text.encode("utf-8") + b"\0"
        )
    for rel_path in sorted(deleted_files):
        digest.update(b"deleted\0" + rel_path.encode("utf-8") + b"\0")
    return digest.hexdigest()[:ID_LENGTH]


def _read_json(path: Path) -> Any:
    """
    Читает служебный JSON-файл.

    Args:
        path: путь к файлу.

    Returns:
        Any: разобранное содержимое либо None, если файла нет.

    Raises:
        StateFormatError: если файл не является корректным JSON.
    """
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise StateFormatError(f"Файл {path} повреждён: {error}") from error


def _write_json(path: Path, payload: Any) -> None:
    """
    Атомарно записывает служебный JSON-файл.

    Args:
        path: путь к файлу.
        payload: данные для записи.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, path)


# region Снимки выгрузок


def get_snapshot_path(base_dir: Path, context_id: str) -> Path:
    """
    Возвращает путь к снимку выгрузки.

    Args:
        base_dir: корень проекта.
        context_id: идентификатор выгрузки.

    Returns:
        Path: путь к .repoport/snapshots/<id>.json
    """
    return get_config_dir(base_dir) / SNAPSHOTS_DIR_NAME / f"{context_id}.json"


def save_snapshot(base_dir: Path, snapshot: Snapshot) -> Path:
    """
    Сохраняет снимок выгрузки.

    Args:
        base_dir: корень проекта.
        snapshot: снимок.

    Returns:
        Path: путь к записанному файлу.
    """
    path = get_snapshot_path(base_dir, snapshot.context_id)
    _write_json(
        path,
        {
            "format_version": STATE_FORMAT_VERSION,
            "id": snapshot.context_id,
            "created": datetime.now().isoformat(timespec="seconds"),
            "counters": snapshot.counters,
            "files": snapshot.files,
        },
    )
    return path


def load_snapshot(base_dir: Path, context_id: str) -> Snapshot | None:
    """
    Загружает снимок выгрузки.

    Args:
        base_dir: корень проекта.
        context_id: идентификатор выгрузки.

    Returns:
        Snapshot | None: снимок либо None, если его нет.

    Raises:
        StateFormatError: если файл снимка повреждён.
    """
    raw = _read_json(get_snapshot_path(base_dir, context_id))
    if raw is None:
        return None
    try:
        return Snapshot(
            context_id=str(raw["id"]),
            files={str(k): str(v) for k, v in raw["files"].items()},
            counters={str(k): int(v) for k, v in raw.get("counters", {}).items()},
        )
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise StateFormatError(f"Снимок {context_id} повреждён: {error}") from error


# endregion


# region Сведения о восстановлении (машина Б)


def save_restore_info(base_dir: Path, info: RestoreInfo) -> None:
    """
    Сохраняет сведения о восстановлении проекта.

    Args:
        base_dir: корень восстановленного проекта.
        info: сведения о восстановлении.
    """
    _write_json(
        get_config_dir(base_dir) / RESTORE_FILE_NAME,
        {
            "format_version": STATE_FORMAT_VERSION,
            "base": info.base,
            "files": sorted(info.files),
            "hashes": info.hashes,
            "touched_files": sorted(info.touched_files),
        },
    )


def load_restore_info(base_dir: Path) -> RestoreInfo | None:
    """
    Загружает сведения о восстановлении проекта.

    Args:
        base_dir: корень проекта.

    Returns:
        RestoreInfo | None: сведения либо None, если проект не восстанавливался.

    Raises:
        StateFormatError: если файл повреждён.
    """
    raw = _read_json(get_config_dir(base_dir) / RESTORE_FILE_NAME)
    if raw is None:
        return None
    try:
        files = frozenset(raw.get("files", []))
        hashes: dict[str, str] = {}
        if "hashes" in raw:
            raw_hashes = raw["hashes"]
            if not isinstance(raw_hashes, dict) or not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in raw_hashes.items()
            ):
                raise TypeError("hashes должен быть объектом строк")
            if set(raw_hashes) != files:
                raise ValueError("ключи hashes не совпадают с files")
            if any(re.fullmatch(r"[0-9a-f]{64}", value) is None for value in raw_hashes.values()):
                raise ValueError("hashes содержит некорректный SHA-256")
            hashes = dict(raw_hashes)
        raw_touched = raw.get("touched_files", [])
        if not isinstance(raw_touched, list) or not all(
            isinstance(path, str) for path in raw_touched
        ):
            raise TypeError("touched_files должен быть списком строк")
        if len(set(raw_touched)) != len(raw_touched):
            raise ValueError("touched_files содержит дубликаты")
        return RestoreInfo(
            base=str(raw.get("base") or ""),
            files=files,
            hashes=hashes,
            touched_files=frozenset(raw_touched),
        )
    except (TypeError, ValueError, AttributeError) as error:
        raise StateFormatError(f"Файл {RESTORE_FILE_NAME} повреждён: {error}") from error


# endregion


# region Плейсхолдеры, ожидающие заполнения


def load_pending(base_dir: Path) -> set[str]:
    """
    Загружает плейсхолдеры, ожидающие заполнения.

    Args:
        base_dir: корень проекта.

    Returns:
        set[str]: плейсхолдеры; пустое множество, если файла нет.

    Raises:
        StateFormatError: если файл повреждён.
    """
    raw = _read_json(get_config_dir(base_dir) / PENDING_FILE_NAME)
    if raw is None:
        return set()
    try:
        return {str(item) for item in raw["placeholders"]}
    except (KeyError, TypeError) as error:
        raise StateFormatError(f"Файл {PENDING_FILE_NAME} повреждён: {error}") from error


def save_pending(base_dir: Path, placeholders: set[str]) -> None:
    """
    Сохраняет плейсхолдеры, ожидающие заполнения. Пустой набор удаляет файл.

    Args:
        base_dir: корень проекта.
        placeholders: плейсхолдеры.
    """
    path = get_config_dir(base_dir) / PENDING_FILE_NAME
    if not placeholders:
        if path.exists():
            path.unlink()
        return
    _write_json(path, {"format_version": STATE_FORMAT_VERSION, "placeholders": sorted(placeholders)})


# endregion


# region Применённые контексты


def load_synced(base_dir: Path) -> set[str]:
    """
    Загружает идентификаторы контекстов, уже применённых через ``-s``.

    Args:
        base_dir: корень проекта.

    Returns:
        set[str]: идентификаторы.

    Raises:
        StateFormatError: если файл повреждён.
    """
    raw = _read_json(get_config_dir(base_dir) / SYNCED_FILE_NAME)
    if raw is None:
        return set()
    try:
        return {str(item) for item in raw["ids"]}
    except (KeyError, TypeError) as error:
        raise StateFormatError(f"Файл {SYNCED_FILE_NAME} повреждён: {error}") from error


def load_sync_base(base_dir: Path) -> str:
    """
    Возвращает идентификатор базового снимка последнего ``-s``.

    Args:
        base_dir: корень проекта.

    Returns:
        str: идентификатор снимка либо пустая строка для старых состояний.

    Raises:
        StateFormatError: если файл повреждён.
    """
    raw = _read_json(get_config_dir(base_dir) / SYNCED_FILE_NAME)
    if raw is None:
        return ""
    try:
        return str(raw.get("base") or "")
    except AttributeError as error:
        raise StateFormatError(f"Файл {SYNCED_FILE_NAME} повреждён: {error}") from error


def load_sync_remap(base_dir: Path, base_id: str) -> dict[str, str]:
    """
    Загружает сохранённое сопоставление плейсхолдеров Б и А.

    Args:
        base_dir: корень проекта.
        base_id: идентификатор базового снимка входящего контекста.

    Returns:
        dict[str, str]: сопоставление для того же base, иначе пустой словарь.

    Raises:
        StateFormatError: если файл повреждён.
    """
    raw = _read_json(get_config_dir(base_dir) / SYNCED_FILE_NAME)
    if raw is None:
        return {}
    try:
        if raw.get("base") != base_id:
            return {}
        remap = raw.get("remap") or {}
        if not isinstance(remap, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in remap.items()
        ):
            raise TypeError("remap должен быть объектом строк")
        return dict(remap)
    except (AttributeError, TypeError) as error:
        raise StateFormatError(f"Файл {SYNCED_FILE_NAME} повреждён: {error}") from error


def mark_synced(
    base_dir: Path,
    context_id: str,
    base_id: str = "",
    remap: dict[str, str] | None = None,
) -> None:
    """
    Отмечает контекст как применённый и сохраняет состояние синхронизации.

    Args:
        base_dir: корень проекта.
        context_id: идентификатор применённого контекста.
        base_id: идентификатор обновлённого базового снимка.
        remap: постоянное сопоставление плейсхолдеров Б и А.
    """
    ids = load_synced(base_dir)
    ids.add(context_id)
    _write_json(
        get_config_dir(base_dir) / SYNCED_FILE_NAME,
        {
            "format_version": STATE_FORMAT_VERSION,
            "ids": sorted(ids),
            "base": base_id,
            "remap": remap or {},
        },
    )


def get_conflicts_dir(base_dir: Path, context_id: str) -> Path:
    """
    Возвращает папку для версий файлов с Б, которые не удалось применить.

    Args:
        base_dir: корень проекта.
        context_id: идентификатор применяемого контекста.

    Returns:
        Path: путь к .repoport/conflicts/<id>/
    """
    return get_config_dir(base_dir) / CONFLICTS_DIR_NAME / context_id


# endregion
