"""Построение парсера аргументов и русская справка CLI."""

from __future__ import annotations

import argparse
import sys
from typing import NoReturn

from repoport import CONFIG_DIR_NAME, PROJECT_NAME, __version__
from repoport.project.config import DEFAULT_OUTPUT_FILE_NAME

KNOWN_COMMANDS = ("init", "md")

RESTORE_FLAGS = ("-r", "--restore")
APPLY_FLAGS = ("-a", "--apply")
SYNC_FLAGS = ("-s", "--sync")

HELP_USAGE = f"""\
{PROJECT_NAME} [init | md] [параметры]
       {PROJECT_NAME} -r ФАЙЛ.md|manifest.json [--dest ПАПКА] [--force]
       {PROJECT_NAME} -a [ПАПКА]
       {PROJECT_NAME} -s ФАЙЛ.md|manifest.json [--dest ПАПКА] [--force]"""

HELP_DESCRIPTION = """\
Собирает проект в один markdown-файл или комплект частей для AI
(секреты маскируются), восстанавливает проект из такого файла или
full-комплекта и переносит изменения обратно.

Без команды выполняется md."""

HELP_EPILOG = f"""\
примеры:

  Собрать контекст:
    {PROJECT_NAME}
        1-й запуск: создаёт {CONFIG_DIR_NAME}/config.toml и prompt.md и останавливается.
    {PROJECT_NAME}
        2-й запуск: записывает {CONFIG_DIR_NAME}/context.md (дата и время — в первой строке)
    {PROJECT_NAME} md --base ~/Projects/my-app --output ~/Desktop/context.md
        При context.split = true --output задаёт каталог с manifest.json, tree.txt и частями.
    {PROJECT_NAME} --prompt rpa
        Использовать встроенный промпт для паспорта RPA-бота.

  Восстановить проект из файла контекста:
    {PROJECT_NAME} -r ~/Downloads/context.md
        Создаёт папку ./<имя проекта> в текущей папке.
    {PROJECT_NAME} -r ~/Downloads/context.md --dest ~/Projects/my-app
        Восстанавливает в указанную папку.
    {PROJECT_NAME} -r ~/Downloads/context/manifest.json --dest ~/Projects/my-app
        Восстанавливает full-комплект; отдельная часть и diff-комплект запрещены.
    {PROJECT_NAME} -r "C:\\Users\\me\\Downloads\\context.md" --dest D:\\Projects\\my-app
        Windows: путь с пробелами берите в кавычки.

  Заполнить плейсхолдеры:
    1. Откройте <проект>/{CONFIG_DIR_NAME}/mask_map.json и впишите значения:
         "__MASK_URL_01__": "https://example.com",
       Пустые значения "" можно оставить — эти плейсхолдеры не тронутся.
       В JSON обратный слэш и кавычка пишутся как \\\\ и \\".
    2. {PROJECT_NAME} -a ~/Projects/my-app
         Подставляет значения в файлы проекта. Без папки — текущая папка.

  Перенести изменения между машинами (А — без нейросети, Б — с нейросетью):
    А: git commit && {PROJECT_NAME}
         Выгрузка и снимок файлов в {CONFIG_DIR_NAME}/snapshots/.
         Передайте на Б файл <проект>/{CONFIG_DIR_NAME}/context.md.
    Б: {PROJECT_NAME} -r ~/Downloads/context.md
         Восстановить проект, поработать с ним, затем:
    Б: {PROJECT_NAME}
         После подтверждения создаёт diff от предыдущей выгрузки Б: изменённые
         и новые файлы, явный список удалений. Без изменений diff не создаётся.
         Новые значения по умолчанию не маскируются; включение: [mask].enabled = true.
         Передайте на А файл <проект>/{CONFIG_DIR_NAME}/context.md.
    А: {PROJECT_NAME} -s ~/Downloads/context.md
         Создаёт, изменяет и удаляет файлы, подставляет настоящие значения.
         Файлы, изменённые на А после выгрузки, не трогаются (конфликт),
         версии с Б кладутся в {CONFIG_DIR_NAME}/conflicts/.
         Новые значения с Б -> впишите в mask_map.json и выполните {PROJECT_NAME} -a.
    А: git diff
         Проверить изменения.

  Справка по команде:
    {PROJECT_NAME} md -h
"""

OPTIONS_TITLE = "параметры"


class _ArgumentParser(argparse.ArgumentParser):
    """Парсер аргументов с единым оформлением ошибок командной строки."""

    def error(self, message: str) -> NoReturn:
        """Печатает использование и ошибку, затем завершает разбор с кодом 2."""
        self.print_usage(sys.stderr)
        self.exit(2, f"[ОШИБКА]: {message}\n")


class _HelpFormatter(argparse.RawTextHelpFormatter):
    """Форматтер справки: сохраняет переводы строк и пишет «Использование:»."""

    def add_usage(self, usage, actions, groups, prefix=None):  # type: ignore[no-untyped-def]
        """Подставляет русский префикс строки использования."""
        return super().add_usage(usage, actions, groups, prefix or "Использование: ")


def _add_help_flag(parser: argparse.ArgumentParser) -> None:
    """
    Добавляет флаг -h/--help с описанием на русском.

    Args:
        parser: парсер, созданный с ``add_help=False``.
    """
    parser.add_argument("-h", "--help", action="help", help="Показать справку и выйти.")


def build_parser() -> argparse.ArgumentParser:
    """
    Создаёт парсер аргументов командной строки.

    Справка на русском. Используется ``RawTextHelpFormatter``, чтобы
    переводы строк в подсказках и примерах сохранялись.

    Returns:
        argparse.ArgumentParser: настроенный парсер.
    """
    parser = _ArgumentParser(
        prog=PROJECT_NAME,
        usage=HELP_USAGE,
        description=HELP_DESCRIPTION,
        epilog=HELP_EPILOG,
        formatter_class=_HelpFormatter,
        add_help=False,
    )
    parser._optionals.title = OPTIONS_TITLE

    subparsers = parser.add_subparsers(
        dest="command", title="команды", metavar="{init,md}"
    )

    restore_group = parser.add_argument_group("восстановление проекта")
    restore_group.add_argument(
        *RESTORE_FLAGS,
        dest="restore",
        metavar="ФАЙЛ.md|manifest.json",
        default="",
        help=(
            "Восстановить проект только из полного файла контекста или\n"
            "full-комплекта manifest.json (diff и отдельные части не подходят).\n"
            "Плейсхолдеры вида __MASK_URL_01__ остаются как есть,\n"
            f"для них создаётся {CONFIG_DIR_NAME}/mask_map.json с пустыми значениями.\n"
            "Если корневого AGENTS.md нет, он создаётся с промптом для coding-агентов.\n"
            "Если корневого .gitignore нет, он создаётся с типовыми записями\n"
            "(.repoport, .venv, .idea, .vscode, .DS_Store, __pycache__ и др.)."
        ),
    )
    restore_group.add_argument(
        "--dest",
        type=str,
        default="",
        metavar="ПАПКА",
        help=(
            "С -r: куда восстановить. По умолчанию: ./<имя проекта>\n"
            "С -s: папка проекта. По умолчанию: текущая папка."
        ),
    )
    restore_group.add_argument(
        "--force",
        action="store_true",
        help=(
            "С -r: разрешить запись в непустую папку (файлы из контекста\n"
            "перезаписываются, остальные не трогаются).\n"
            "С -s: применить повторно или без снимка выгрузки."
        ),
    )

    apply_group = parser.add_argument_group("заполнение плейсхолдеров")
    apply_group.add_argument(
        *APPLY_FLAGS,
        dest="apply",
        nargs="?",
        const=".",
        default=None,
        metavar="ПАПКА",
        help=(
            f"Подставить значения из {CONFIG_DIR_NAME}/mask_map.json вместо\n"
            "ожидающих плейсхолдеров (после -r или -s). По умолчанию:\n"
            "текущая папка. Пустые значения пропускаются."
        ),
    )

    sync_group = parser.add_argument_group("перенос изменений с другой машины")
    sync_group.add_argument(
        *SYNC_FLAGS,
        dest="sync",
        metavar="ФАЙЛ.md|manifest.json",
        default="",
        help=(
            "Применить к проекту полный контекст или diff с другой машины,\n"
            "одиночный Markdown либо комплект через manifest.json.\n"
            "поверх выгрузки этого проекта: создать, изменить и удалить\n"
            "файлы, подставить настоящие значения. Файлы, изменённые здесь\n"
            "после выгрузки, не трогаются и показываются как конфликты."
        ),
    )

    _add_help_flag(parser)
    parser.add_argument(
        "--version",
        action="version",
        version=f"{PROJECT_NAME} {__version__}",
        help="Показать версию и выйти.",
    )

    base_help = "Папка проекта. По умолчанию: текущая папка."

    init_parser = subparsers.add_parser(
        "init",
        usage=f"{PROJECT_NAME} init [--base ПАПКА]",
        add_help=False,
        formatter_class=_HelpFormatter,
        help=(
            f"Создать настройки: {CONFIG_DIR_NAME}/config.toml, prompt.md\n"
            f"и глобальный ~/{CONFIG_DIR_NAME}/config.toml (если их нет)."
        ),
        description="Создать файлы настроек, если их нет. Существующие файлы не меняются.",
    )
    init_parser._optionals.title = OPTIONS_TITLE
    init_parser.add_argument(
        "--base", type=str, default=".", metavar="ПАПКА", help=base_help
    )
    _add_help_flag(init_parser)

    md_parser = subparsers.add_parser(
        "md",
        usage=(
            f"{PROJECT_NAME} md [--base ПАПКА] [--output ФАЙЛ.md|КАТАЛОГ] "
            "[--prompt ИМЯ] [--yes]"
        ),
        add_help=False,
        formatter_class=_HelpFormatter,
        help="Собрать полный контекст или diff в восстановленном проекте.",
        description=(
            "Собрать полный markdown-контекст в обычном проекте\n"
            "или инкрементальный diff в восстановленном проекте.\n"
            "На первом запуске создаёт настройки и останавливается."
        ),
    )
    md_parser._optionals.title = OPTIONS_TITLE
    md_parser.add_argument(
        "--base", type=str, default=".", metavar="ПАПКА", help=base_help
    )
    md_parser.add_argument(
        "--output",
        type=str,
        default="",
        metavar="ФАЙЛ.md|КАТАЛОГ",
        help=(
            f"Выходной файл. По умолчанию: {CONFIG_DIR_NAME}/{DEFAULT_OUTPUT_FILE_NAME}\n"
            "При [context].split = true задаёт каталог комплекта, по умолчанию:\n"
            f"{CONFIG_DIR_NAME}/context/ с manifest.json, tree.txt и part-NNN.md.\n"
            "Каталог комплекта не должен совпадать с корнем --base.\n"
            "Одиночный файл перезаписывается при каждой генерации."
        ),
    )
    md_parser.add_argument(
        "--prompt",
        type=str,
        default="",
        metavar="ИМЯ",
        help=(
            "Промпт в начале контекста: default, rpa или имя из\n"
            f"{CONFIG_DIR_NAME}/prompts/. По умолчанию: {CONFIG_DIR_NAME}/prompt.md.\n"
            "В восстановленном проекте стандартный промпт не добавляется\n"
            "без явного --prompt."
        ),
    )
    md_parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help=(
            "Создать diff без подтверждения. Используется только\n"
            "в восстановленном проекте; на полный контекст не влияет."
        ),
    )
    _add_help_flag(md_parser)

    return parser


def _normalize_argv(argv: list[str]) -> list[str]:
    """
    Подставляет подкоманду ``md`` при её отсутствии.

    Это сохраняет обратную совместимость с вызовом вида
    ``repoport --base . --output context.md``. Вызов с параметрами
    восстановления (``-r``, ``--dest``, ``--force``) не дополняется:
    восстановление работает без подкоманды, а ``--dest``/``--force`` без ``-r``
    получают понятную ошибку в ``main``.

    Args:
        argv: аргументы командной строки без имени программы.

    Returns:
        list[str]: аргументы с явной подкомандой.
    """
    if not argv:
        return ["md"]
    if argv[0] in KNOWN_COMMANDS or argv[0] in ("-h", "--help", "--version"):
        return argv
    flag_args = (*RESTORE_FLAGS, *APPLY_FLAGS, *SYNC_FLAGS, "--dest", "--force")
    prefixes = ("--restore=", "--dest=", "--apply=", "--sync=")
    if any(arg in flag_args or arg.startswith(prefixes) for arg in argv):
        return argv
    return ["md", *argv]
