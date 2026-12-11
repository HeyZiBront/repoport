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


def _print_paths(marker: str, paths: list[str], limit: int = 20) -> None:
    """
    Печатает список путей с маркером, не больше limit строк.

    Args:
        marker: символ перед путём (``+``, ``~``, ``-``).
        paths: относительные пути.
        limit: сколько строк показать.
    """
    for rel_path in paths[:limit]:
        print(f"   {marker} {rel_path}")
    if len(paths) > limit:
        print(f"   … и ещё {len(paths) - limit}")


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
        print(f"[ОШИБКА] Файл {context_path} не найден.", file=sys.stderr)
        return EXIT_ERROR

    base_dir = _resolve_base_dir(args.dest or ".")
    if base_dir is None:
        return EXIT_ERROR

    try:
        parsed = load_context_source(context_path)
    except ContextFormatError as error:
        print(f"[ОШИБКА] Файл {context_path} не разобран: {error}", file=sys.stderr)
        return EXIT_ERROR

    try:
        mask_map = MaskMap.load(get_mask_map_path(base_dir))
        pending = load_pending(base_dir)
        synced = load_synced(base_dir)
        snapshot = load_snapshot(base_dir, parsed.base_id) if parsed.base_id else None
        remap = load_sync_remap(base_dir, parsed.base_id) if parsed.base_id else {}
    except (MaskMapFormatError, StateFormatError) as error:
        print(f"[ОШИБКА] {error}", file=sys.stderr)
        return EXIT_ERROR

    if parsed.context_id and parsed.context_id in synced and not args.force:
        print(
            f"[ОШИБКА] Контекст {parsed.context_id} уже применён к этому проекту. "
            "Чтобы применить повторно (например, после git checkout), добавьте --force.",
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
                f"[ОШИБКА] Нельзя определить, что изменилось: {reason}.\n"
                "   Без снимка удаления и конфликты не проверяются. Чтобы просто записать "
                "файлы из контекста поверх проекта, добавьте --force.",
                file=sys.stderr,
            )
            return EXIT_ERROR
        print(
            f"[ВНИМАНИЕ] {reason.capitalize()}: файлы записываются поверх, удаления не применяются."
        )

    try:
        report, new_pending = sync_project(parsed, base_dir, mask_map, snapshot, remap)
    except UnsafePathError as error:
        print(f"[ОШИБКА] {error}", file=sys.stderr)
        return EXIT_ERROR

    mask_map.save()
    if parsed.base_id and snapshot is not None:
        save_snapshot(
            base_dir,
            Snapshot(
                context_id=parsed.base_id,
                files=report.snapshot_files,
                counters=dict(snapshot.counters),
            ),
        )
    save_pending(base_dir, pending | new_pending)
    if parsed.context_id:
        mark_synced(base_dir, parsed.context_id, parsed.base_id, remap)

    changed = len(report.created) + len(report.updated) + len(report.deleted)
    print(
        f"[OK] Применено из {context_path.name}: создано {len(report.created)}, "
        f"изменено {len(report.updated)}, удалено {len(report.deleted)}, "
        f"без изменений {report.unchanged}"
    )
    _print_paths("+", report.created)
    _print_paths("~", report.updated)
    _print_paths("-", report.deleted)

    if report.conflicts:
        print(f"[ВНИМАНИЕ] Конфликты: {len(report.conflicts)} — эти файлы не тронуты:")
        for rel_path, reason in report.conflicts:
            print(f"   ! {rel_path} — {reason}")
        if report.conflicts_dir is not None:
            print(f"   Версии с другой машины сохранены в {report.conflicts_dir}")

    if report.new_placeholders:
        print(
            f"[i] Новые значения с другой машины: {len(report.new_placeholders)}. "
            f"Впишите их в {CONFIG_DIR_NAME}/mask_map.json и выполните {PROJECT_NAME} -a:"
        )
        for placeholder, (rel_path, line) in sorted(report.new_placeholders.items()):
            print(f"   {placeholder}  {rel_path}:{line}")

    if changed:
        print("   Проверьте изменения: git diff")
    return EXIT_OK
