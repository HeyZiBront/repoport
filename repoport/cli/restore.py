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
        print(f"[ОШИБКА] Файл {context_path} не найден.", file=sys.stderr)
        return EXIT_ERROR

    try:
        parsed = load_context_source(context_path)
    except ContextFormatError as error:
        print(f"[ОШИБКА] Файл {context_path} не разобран: {error}", file=sys.stderr)
        return EXIT_ERROR

    if parsed.is_diff:
        print(
            f"[ОШИБКА] Файл {context_path} содержит diff и не может использоваться "
            "для восстановления проекта. Используйте его с -s.",
            file=sys.stderr,
        )
        return EXIT_ERROR

    destination = Path(args.dest) if args.dest else Path.cwd() / parsed.root_name

    try:
        report = restore_project(parsed, destination, force=args.force)
    except (UnsafePathError, DestinationNotEmptyError) as error:
        print(f"[ОШИБКА] {error}", file=sys.stderr)
        return EXIT_ERROR

    for warning in report.warnings:
        print(f"[ВНИМАНИЕ] {warning}")

    print(f"[OK] Восстановлено файлов: {report.written} -> {report.destination}")

    agents_file = init_agents_md(report.destination)
    if agents_file is not None:
        print(f"[i] Создан файл: {agents_file}")

    gitignore_file = init_gitignore(report.destination)
    if gitignore_file is not None:
        print(f"[i] Создан файл: {gitignore_file}")

    try:
        total, _ = write_placeholder_template(report.destination, parsed)
    except MaskMapFormatError as error:
        print(f"[ОШИБКА] {error}", file=sys.stderr)
        return EXIT_ERROR

    if total:
        map_path = get_mask_map_path(report.destination)
        print(
            f"[i] Плейсхолдеров в файлах: {total}. Впишите значения в {map_path}\n"
            f"   и выполните: {PROJECT_NAME} -a {report.destination}"
        )
    return EXIT_OK
