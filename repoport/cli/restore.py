"""Обработчик восстановления проекта из контекста."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from repoport import PROJECT_NAME
from repoport.context.parser import ContextFormatError
from repoport.context.parts import load_context_source
from repoport.masking import MaskMapFormatError
from repoport.project.config import get_mask_map_path, init_agents_md, init_gitignore
from repoport.transfer.paths import UnsafePathError
from repoport.transfer.restore import (
    DestinationNotEmptyError,
    restore_project,
    write_placeholder_template,
)
from repoport.cli.common import EXIT_ERROR, EXIT_OK


def command_restore(args: argparse.Namespace) -> int:
    """
    Выполняет восстановление проекта из контекста (флаг ``-r``).

    Args:
        args: разобранные аргументы командной строки.

    Returns:
        int: код возврата процесса.
    """
    context_path = Path(args.restore).expanduser()
    if not context_path.is_file():
        print(f"[ОШИБКА]: Файл не найден: {context_path}", file=sys.stderr)
        return EXIT_ERROR

    try:
        parsed = load_context_source(context_path)
    except ContextFormatError as error:
        print(
            f"[ОШИБКА]: Не удалось разобрать контекст {context_path}: {error}",
            file=sys.stderr,
        )
        return EXIT_ERROR

    if parsed.is_diff:
        print(
            f"[ОШИБКА]: Diff не подходит для восстановления проекта: {context_path}\n"
            f"  Примените его к существующему проекту: {PROJECT_NAME} -s {context_path}",
            file=sys.stderr,
        )
        return EXIT_ERROR

    destination = Path(args.dest) if args.dest else Path.cwd() / parsed.root_name

    try:
        report = restore_project(parsed, destination, force=args.force)
    except (UnsafePathError, DestinationNotEmptyError) as error:
        print(f"[ОШИБКА]: {error}", file=sys.stderr)
        return EXIT_ERROR

    for warning in report.warnings:
        print(f"[ВНИМАНИЕ]: {warning}")

    print(f"[ГОТОВО]: Проект восстановлен: {report.destination}")
    print(f"  Восстановлено файлов: {report.written}")

    agents_file = init_agents_md(report.destination)
    if agents_file is not None:
        print(f"[ГОТОВО]: Файл создан: {agents_file}")

    gitignore_file = init_gitignore(report.destination)
    if gitignore_file is not None:
        print(f"[ГОТОВО]: Файл создан: {gitignore_file}")

    try:
        total, _ = write_placeholder_template(report.destination, parsed)
    except MaskMapFormatError as error:
        print(f"[ОШИБКА]: {error}", file=sys.stderr)
        return EXIT_ERROR

    if total:
        map_path = get_mask_map_path(report.destination)
        print(f"[ИНФО]: Плейсхолдеры требуют заполнения: {total}")
        print(f"  Впишите значения в {map_path}")
        print(f"  Затем выполните: {PROJECT_NAME} -a {report.destination}")
    return EXIT_OK
