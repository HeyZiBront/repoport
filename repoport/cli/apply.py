"""Обработчик подстановки значений плейсхолдеров."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from repoport import PROJECT_NAME
from repoport.cli.common import EXIT_ERROR, EXIT_OK, _resolve_base_dir
from repoport.masking import MaskMap, MaskMapFormatError
from repoport.project.collector import UndecodableFileError
from repoport.project.config import ConfigError, get_mask_map_path, load_settings
from repoport.project.ignores import FileFilter
from repoport.transfer.apply import apply_mask_map
from repoport.transfer.state import (
    StateFormatError,
    load_pending,
    load_restore_info,
    load_snapshot,
    load_sync_base,
    save_pending,
    save_snapshot,
    sha256_bytes,
)


def command_apply(args: argparse.Namespace) -> int:
    """
    Подставляет значения из ``.repoport/mask_map.json`` в файлы проекта (флаг ``-a``).

    Args:
        args: разобранные аргументы командной строки.

    Returns:
        int: код возврата процесса.
    """
    base_dir = _resolve_base_dir(args.apply)
    if base_dir is None:
        return EXIT_ERROR

    map_path = get_mask_map_path(base_dir)
    if not map_path.exists():
        print(
            f"[ОШИБКА]: Карта маскирования не найдена: {map_path}\n"
            f"  Она создаётся при восстановлении проекта: {PROJECT_NAME} -r <контекст>",
            file=sys.stderr,
        )
        return EXIT_ERROR

    try:
        settings = load_settings(base_dir)
        mask_map = MaskMap.load(map_path)
        pending = load_pending(base_dir)
        restore_info = load_restore_info(base_dir)
        sync_base = load_sync_base(base_dir)
        sync_snapshot = load_snapshot(base_dir, sync_base) if sync_base else None
        matched_files: set[str] = set()
        if sync_snapshot is not None:
            for rel_path, exported in sync_snapshot.files.items():
                path = base_dir / rel_path
                if path.is_file() and sha256_bytes(path.read_bytes()) == exported:
                    matched_files.add(rel_path)
    except (ConfigError, MaskMapFormatError, StateFormatError) as error:
        print(f"[ОШИБКА]: {error}", file=sys.stderr)
        return EXIT_ERROR

    if not pending:
        print("[ИНФО]: Плейсхолдеры, ожидающие заполнения, не найдены")
        return EXIT_OK

    forced_files = restore_info.files if restore_info is not None else frozenset()
    try:
        report = apply_mask_map(
            base_dir,
            FileFilter.from_settings(base_dir, settings, forced_files),
            mask_map,
            pending,
        )
    except UndecodableFileError as error:
        print(f"[ОШИБКА]: {error}", file=sys.stderr)
        return EXIT_ERROR

    save_pending(base_dir, pending - report.applied)

    if sync_snapshot is not None:
        snapshot_changed = False
        for rel_path in matched_files:
            path = base_dir / rel_path
            if not path.is_file():
                continue
            digest = sha256_bytes(path.read_bytes())
            if digest != sync_snapshot.files[rel_path]:
                sync_snapshot.files[rel_path] = digest
                snapshot_changed = True
        if snapshot_changed:
            save_snapshot(base_dir, sync_snapshot)

    if report.replacements:
        print(f"[ГОТОВО]: Значения подставлены: {report.replacements}")
        print(f"  Изменено файлов: {report.files_changed}")
    elif not report.unfilled and not report.unknown:
        print("[ИНФО]: Ожидающие плейсхолдеры в файлах проекта не найдены")

    if report.filled:
        print(f"[ИНФО]: Значения из {map_path.name} подставлены: {len(report.applied)}")
        for placeholder, rel_path in sorted(report.filled):
            print(f"    - {placeholder}: {rel_path}")

    if report.unfilled:
        print(
            f"[ВНИМАНИЕ]: Плейсхолдеры без значений в {map_path.name}: "
            f"{len(report.unfilled)}"
        )
        for placeholder, rel_path in sorted(report.unfilled.items()):
            print(f"    - {placeholder}: {rel_path}")

    if report.unknown:
        print(f"[ВНИМАНИЕ]: Плейсхолдеры отсутствуют в {map_path.name}: {len(report.unknown)}")
        for placeholder, rel_path in sorted(report.unknown.items()):
            print(f"    - {placeholder}: {rel_path}")

    return EXIT_OK
