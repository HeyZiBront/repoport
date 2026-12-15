"""
Командная строка repoport.

Команды:
- ``repoport init`` — создать конфиг проекта и глобальный конфиг пользователя;
- ``repoport md`` — собрать полный Markdown-контекст в обычном проекте
  или инкрементальный diff в восстановленном, одиночным файлом или комплектом;
- ``repoport -r <файл|manifest.json>`` — восстановить проект из полного контекста;
- ``repoport -a [папка]`` — подставить значения ожидающих плейсхолдеров;
- ``repoport -s <файл|manifest.json>`` — применить полный контекст или diff
  с другой машины.

Вызов без подкоманды эквивалентен ``repoport md``. Если проект ещё не настроен,
``md`` выполняет ``init`` и останавливается, чтобы пользователь мог поправить
настройки до первой генерации.
"""

from __future__ import annotations

import sys

from repoport.cli.apply import command_apply
from repoport.cli.common import EXIT_ERROR, _configure_utf8_output
from repoport.cli.generate import command_init, command_md
from repoport.cli.parser import _normalize_argv, build_parser
from repoport.cli.restore import command_restore
from repoport.cli.sync import command_sync


def main(argv: list[str] | None = None) -> int:
    """
    Точка входа CLI.

    Args:
        argv: аргументы командной строки без имени программы.
            По умолчанию берутся из ``sys.argv``.

    Returns:
        int: код возврата процесса.
    """
    _configure_utf8_output()
    parser = build_parser()
    args = parser.parse_args(
        _normalize_argv(list(sys.argv[1:] if argv is None else argv))
    )

    modes = [flag for flag, value in (("-r", args.restore), ("-s", args.sync)) if value]
    if args.apply is not None:
        modes.append("-a")
    if len(modes) > 1:
        parser.error(f"Параметры {' и '.join(modes)} нельзя использовать вместе")
    if modes and args.command:
        parser.error(
            f"Параметр {modes[0]} нельзя использовать вместе с командой {args.command}"
        )
    if (args.dest or args.force) and not (args.restore or args.sync):
        parser.error("Параметры --dest и --force используются только с -r или -s")

    if args.apply is not None:
        return command_apply(args)
    if args.restore:
        return command_restore(args)
    if args.sync:
        return command_sync(args)

    if args.command == "init":
        return command_init(args)
    if args.command == "md":
        return command_md(args)

    parser.print_help()
    return EXIT_ERROR
