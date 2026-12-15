"""Обработчик применения изменений с другой машины."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from repoport import CONFIG_DIR_NAME, PROJECT_NAME
from repoport.cli.common import EXIT_ERROR, EXIT_OK, _resolve_base_dir
from repoport.context.parser import ContextFormatError
from repoport.context.parts import load_context_source
from repoport.masking import MaskMap, MaskMapFormatError
from repoport.project.config import get_mask_map_path
from repoport.transfer.paths import UnsafePathError
from repoport.transfer.state import (
    Snapshot,
    StateFormatError,
    load_pending,
    load_snapshot,
    load_sync_remap,
    load_synced,
    mark_synced,
    save_pending,
    save_snapshot,
)
from repoport.transfer.sync import sync_project


def _print_paths(title: str, marker: str, paths: list[str], limit: int = 20) -> None:
    """
    Печатает число путей и список с маркером, не больше limit строк.

    Args:
        title: название группы изменений.
        marker: символ перед путём (``+``, ``~``, ``-``).
        paths: относительные пути.
        limit: сколько строк показать.
    """
    if not paths:
        return
    print(f"  {title}: {len(paths)}")
    for rel_path in paths[:limit]:
        print(f"    {marker} {rel_path}")
    if len(paths) > limit:
        print(f"    … и ещё {len(paths) - limit}")


def command_sync(args: argparse.Namespace) -> int:
    """
    Применяет к проекту контекст, изменённый на другой машине (флаг ``-s``).

    Args:
        args: разобранные аргументы командной строки.

    Returns:
        int: код возврата процесса.
    """
    context_path = Path(args.sync).expanduser()
    if not context_path.is_file():
        print(f"[ОШИБКА]: Файл не найден: {context_path}", file=sys.stderr)
        return EXIT_ERROR

    base_dir = _resolve_base_dir(args.dest or ".")
    if base_dir is None:
        return EXIT_ERROR

    try:
        parsed = load_context_source(context_path)
    except ContextFormatError as error:
        print(
            f"[ОШИБКА]: Не удалось разобрать контекст {context_path}: {error}",
            file=sys.stderr,
        )
        return EXIT_ERROR

    try:
        mask_map = MaskMap.load(get_mask_map_path(base_dir))
        pending = load_pending(base_dir)
        synced = load_synced(base_dir)
        snapshot = load_snapshot(base_dir, parsed.base_id) if parsed.base_id else None
        remap = load_sync_remap(base_dir, parsed.base_id) if parsed.base_id else {}
    except (MaskMapFormatError, StateFormatError) as error:
        print(f"[ОШИБКА]: {error}", file=sys.stderr)
        return EXIT_ERROR

    if parsed.context_id and parsed.context_id in synced and not args.force:
        print(
            f"[ОШИБКА]: Контекст уже применён к этому проекту: {parsed.context_id}\n"
            "  Для повторного применения добавьте --force",
            file=sys.stderr,
        )
        return EXIT_ERROR

    if snapshot is None:
        reason = (
            f"снимок выгрузки {parsed.base_id} не найден в {CONFIG_DIR_NAME}/snapshots/"
            if parsed.base_id
            else "в контексте нет ссылки на выгрузку (base)"
        )
        if not args.force:
            print(
                f"[ОШИБКА]: Невозможно определить изменения: {reason}\n"
                "  Без снимка удаления и конфликты не проверяются. "
                "Для записи файлов поверх проекта добавьте --force",
                file=sys.stderr,
            )
            return EXIT_ERROR
        print(
            f"[ВНИМАНИЕ]: {reason.capitalize()}. "
            "Файлы будут записаны поверх проекта; удаления не будут применены"
        )

    try:
        report, new_pending = sync_project(parsed, base_dir, mask_map, snapshot, remap)
    except UnsafePathError as error:
        print(f"[ОШИБКА]: {error}", file=sys.stderr)
        return EXIT_ERROR

    mask_map.save()
    next_base_id = (
        parsed.context_id if parsed.is_diff and snapshot is not None else parsed.base_id
    )
    if next_base_id and snapshot is not None:
        save_snapshot(
            base_dir,
            Snapshot(
                context_id=next_base_id,
                files=report.snapshot_files,
                counters=dict(snapshot.counters),
            ),
        )
    save_pending(base_dir, pending | new_pending)
    if parsed.context_id:
        mark_synced(base_dir, parsed.context_id, next_base_id, remap)

    changed = len(report.created) + len(report.updated) + len(report.deleted)
    print(f"[ГОТОВО]: Изменения применены: {context_path.name}")
    _print_paths("Создано", "+", report.created)
    _print_paths("Изменено", "~", report.updated)
    _print_paths("Удалено", "-", report.deleted)
    print(f"  Без изменений: {report.unchanged}")

    if report.conflicts:
        print(f"[ВНИМАНИЕ]: Конфликты синхронизации: {len(report.conflicts)}")
        print("  Конфликтующие файлы не изменены:")
        for rel_path, reason in report.conflicts:
            print(f"    ! {rel_path} — {reason}")
        if report.conflicts_dir is not None:
            print(f"  Версии с другой машины сохранены: {report.conflicts_dir}")

    if report.new_placeholders:
        print(f"[ИНФО]: Новые плейсхолдеры с другой машины: {len(report.new_placeholders)}")
        print(
            f"  Впишите их значения в {CONFIG_DIR_NAME}/mask_map.json "
            f"и выполните: {PROJECT_NAME} -a"
        )
        for placeholder, (rel_path, line) in sorted(report.new_placeholders.items()):
            print(f"    - {placeholder}: {rel_path}:{line}")

    if changed:
        print("[ИНФО]: Проверьте изменения: git diff")
    return EXIT_OK
