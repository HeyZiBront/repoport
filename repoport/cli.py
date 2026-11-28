"""
CLI утилиты repoport.

Команды:

- ``repoport init`` — создать конфиг проекта (``.repoport/config.toml``,
  ``.repoport/prompt.md``) и глобальный конфиг пользователя, если их нет
- ``repoport md`` — собрать markdown-контекст проекта для передачи в LLM
- ``repoport -r <файл>`` — восстановить проект из markdown-контекста
  (например, на другом компьютере); плейсхолдеры маскирования остаются,
  для них создаётся шаблон ``.repoport/mask_map.json`` с пустыми значениями;
  если корневого ``AGENTS.md`` нет, он создаётся с промптом для coding-агентов
- ``repoport -a [папка]`` — подставить заполненные значения из
  ``.repoport/mask_map.json`` вместо ожидающих плейсхолдеров в файлах проекта
- ``repoport -s <файл>`` — применить к проекту изменения, сделанные на
  другой машине поверх выгрузки этого проекта (создание, изменение и
  удаление файлов, конфликты, новые значения)

Вызов без подкоманды эквивалентен ``repoport md``. Если проект ещё не
настроен, ``md`` выполняет ``init`` и останавливается, чтобы пользователь
мог поправить настройки до первой генерации. Типичный сценарий:

    repoport   # первый запуск: создаёт файлы настроек
    repoport   # второй запуск: создаёт контекст
"""

from __future__ import annotations

import argparse
import dataclasses
import sys
from datetime import datetime
from pathlib import Path

from repoport import __version__
from repoport.apply import apply_mask_map
from repoport.collector import (
    CollectedFile,
    ProjectSnapshot,
    UndecodableFileError,
    collect_project,
)
from repoport.config import (
    CONFIG_FILE_NAME,
    DEFAULT_OUTPUT_FILE_NAME,
    PROMPT_FILE_NAME,
    ConfigError,
    get_config_dir,
    get_global_config_path,
    get_mask_map_path,
    get_project_config_path,
    init_agents_md,
    init_global,
    init_project,
    load_prompt_header,
    load_settings,
)
from repoport.ignores import FileFilter
from repoport.masking import (
    MaskingStats,
    MaskMap,
    MaskMapFormatError,
    PersonRule,
    compile_person_rule,
    compile_term_rules,
    mask_text,
)
from repoport.masking.engine import escape_literal_placeholders
from repoport.masking.mask_map import PLACEHOLDER_RE
from repoport.render_md import render_markdown
from repoport.restore import (
    ContextFormatError,
    DestinationNotEmptyError,
    UnsafePathError,
    load_context,
    restore_project,
    write_placeholder_template,
)
from repoport.scanner import (
    SCAN_SIZE_WARNING_BYTES,
    print_scan_summary,
    print_size_hints,
    scan_project,
)
from repoport.state import (
    Snapshot,
    StateFormatError,
    compute_context_id,
    load_pending,
    load_restore_info,
    load_snapshot,
    load_sync_base,
    load_sync_remap,
    load_synced,
    mark_synced,
    save_pending,
    save_snapshot,
    sha256_bytes,
    sha256_text,
)
from repoport.sync import sync_project

EXIT_OK = 0
EXIT_ERROR = 1

KNOWN_COMMANDS = ("init", "md")


RESTORE_FLAGS = ("-r", "--restore")
APPLY_FLAGS = ("-a", "--apply")
SYNC_FLAGS = ("-s", "--sync")

HELP_USAGE = """\
repoport [init | md] [параметры]
       repoport -r ФАЙЛ.md [--dest ПАПКА] [--force]
       repoport -a [ПАПКА]
       repoport -s ФАЙЛ.md [--dest ПАПКА] [--force]"""

HELP_DESCRIPTION = """\
Собирает проект в один markdown-файл для AI (секреты маскируются),
восстанавливает проект из такого файла и переносит изменения обратно.

Без команды выполняется md."""

HELP_EPILOG = """\
примеры:

  Собрать контекст:
    repoport
        1-й запуск: создаёт .repoport/config.toml и prompt.md и останавливается.
    repoport
        2-й запуск: записывает .repoport/context.md (дата и время — в первой строке)
    repoport md --base ~/Projects/my-app --output ~/Desktop/context.md

  Восстановить проект из файла контекста:
    repoport -r ~/Downloads/context.md
        Создаёт папку ./<имя проекта> в текущей папке.
    repoport -r ~/Downloads/context.md --dest ~/Projects/my-app
        Восстанавливает в указанную папку.
    repoport -r "C:\\Users\\me\\Downloads\\context.md" --dest D:\\Projects\\my-app
        Windows: путь с пробелами берите в кавычки.

  Заполнить плейсхолдеры:
    1. Откройте <проект>/.repoport/mask_map.json и впишите значения:
         "__MASK_URL_01__": "https://example.com",
       Пустые значения "" можно оставить — эти плейсхолдеры не тронутся.
       В JSON обратный слэш и кавычка пишутся как \\\\ и \\".
    2. repoport -a ~/Projects/my-app
         Подставляет значения в файлы проекта. Без папки — текущая папка.

  Перенести изменения между машинами (А — без нейросети, Б — с нейросетью):
    А: git commit && repoport
         Выгрузка и снимок файлов в .repoport/snapshots/.
         Передайте на Б файл <проект>/.repoport/context.md.
    Б: repoport -r ~/Downloads/context.md
         Восстановить проект, поработать с ним, затем:
    Б: repoport
         Новый контекст «поверх» выгрузки А.
         Новые значения по умолчанию не маскируются; включение: [mask].enabled = true.
         Передайте на А файл <проект>/.repoport/context.md.
    А: repoport -s ~/Downloads/context.md
         Создаёт, изменяет и удаляет файлы, подставляет настоящие значения.
         Файлы, изменённые на А после выгрузки, не трогаются (конфликт),
         версии с Б кладутся в .repoport/conflicts/.
         Новые значения с Б -> впишите в mask_map.json и выполните repoport -a.
    А: git diff
         Проверить изменения.

  Справка по команде:
    repoport md -h
"""

OPTIONS_TITLE = "параметры"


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
    parser = argparse.ArgumentParser(
        prog="repoport",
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
        metavar="ФАЙЛ.md",
        default="",
        help=(
            "Восстановить проект из файла контекста.\n"
            "Плейсхолдеры вида __MASK_URL_01__ остаются как есть,\n"
            "для них создаётся .repoport/mask_map.json с пустыми значениями.\n"
            "Если корневого AGENTS.md нет, он создаётся с промптом для coding-агентов."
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
            "Подставить значения из .repoport/mask_map.json вместо\n"
            "ожидающих плейсхолдеров (после -r или -s). По умолчанию:\n"
            "текущая папка. Пустые значения пропускаются."
        ),
    )

    sync_group = parser.add_argument_group("перенос изменений с другой машины")
    sync_group.add_argument(
        *SYNC_FLAGS,
        dest="sync",
        metavar="ФАЙЛ.md",
        default="",
        help=(
            "Применить к проекту контекст, изменённый на другой машине\n"
            "поверх выгрузки этого проекта: создать, изменить и удалить\n"
            "файлы, подставить настоящие значения. Файлы, изменённые здесь\n"
            "после выгрузки, не трогаются и показываются как конфликты."
        ),
    )

    _add_help_flag(parser)
    parser.add_argument(
        "--version",
        action="version",
        version=f"repoport {__version__}",
        help="Показать версию и выйти.",
    )

    base_help = "Папка проекта. По умолчанию: текущая папка."

    init_parser = subparsers.add_parser(
        "init",
        usage="repoport init [--base ПАПКА]",
        add_help=False,
        formatter_class=_HelpFormatter,
        help=(
            "Создать настройки: .repoport/config.toml, prompt.md\n"
            "и глобальный ~/.repoport/config.toml (если их нет)."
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
        usage="repoport md [--base ПАПКА] [--output ФАЙЛ.md]",
        add_help=False,
        formatter_class=_HelpFormatter,
        help="Собрать файл контекста (команда по умолчанию).",
        description=(
            "Собрать markdown-контекст проекта.\n"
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
        metavar="ФАЙЛ.md",
        help=(
            f"Выходной файл. По умолчанию: .repoport/{DEFAULT_OUTPUT_FILE_NAME}\n"
            "(перезаписывается при каждой генерации)."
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


def _resolve_base_dir(base: str) -> Path | None:
    """
    Вычисляет и проверяет корень проекта.

    Args:
        base: значение аргумента --base.

    Returns:
        Path | None: абсолютный путь либо None, если каталога нет
            (сообщение об ошибке уже напечатано).
    """
    base_dir = Path(base).expanduser().resolve()
    if not base_dir.is_dir():
        print(f"[ОШИБКА] Директория {base_dir} не найдена.", file=sys.stderr)
        return None
    return base_dir


def _resolve_output_path(base_dir: Path, output: str) -> Path:
    """
    Вычисляет путь выходного файла.

    Без --output — ``.repoport/context.md``, файл перезаписывается при
    каждой генерации. Явно заданный путь используется как есть.

    Args:
        base_dir: корень проекта.
        output: значение аргумента --output (может быть пустым).

    Returns:
        Path: абсолютный путь выходного файла.
    """
    if not output:
        return get_config_dir(base_dir) / DEFAULT_OUTPUT_FILE_NAME

    output_path = Path(output).expanduser()
    if not output_path.is_absolute():
        output_path = (base_dir / output_path).resolve()
    return output_path


def _exclude_output(file_filter: FileFilter, output_file: Path) -> FileFilter:
    """
    Исключает выходной файл из контекста, если он лежит внутри проекта.

    Иначе при ``--output context.md`` предыдущий контекст попадал бы
    в следующий.

    Args:
        file_filter: фильтр файлов проекта.
        output_file: абсолютный путь выходного файла.

    Returns:
        FileFilter: фильтр с дополнительным правилом-путём.
    """
    try:
        rel_path = output_file.relative_to(file_filter.base_dir).as_posix()
    except ValueError:
        return file_filter

    return dataclasses.replace(
        file_filter, path_rules=file_filter.path_rules | {rel_path}
    )


def _run_init(base_dir: Path) -> None:
    """
    Создаёт недостающие файлы настроек и печатает, где они лежат.

    Args:
        base_dir: корень проекта.
    """
    restored = (get_config_dir(base_dir) / "restore.json").exists()
    for created in init_project(base_dir, mask_enabled=not restored):
        print(f"[i] Создан файл: {created}")

    global_created = init_global()
    if global_created is not None:
        print(f"[i] Создан глобальный конфиг: {global_created}")
    else:
        print(f"[i] Глобальный конфиг: {get_global_config_path()}")



def command_init(args: argparse.Namespace) -> int:
    """
    Выполняет команду ``init``: создаёт файлы настроек.

    Существующие файлы не перезаписываются.

    Args:
        args: разобранные аргументы командной строки.

    Returns:
        int: код возврата процесса.
    """
    base_dir = _resolve_base_dir(args.base)
    if base_dir is None:
        return EXIT_ERROR

    _run_init(base_dir)
    return EXIT_OK


def _mask_snapshot(
    snapshot: ProjectSnapshot,
    mask_map: MaskMap,
    mask_terms: tuple[str, ...],
    pending: set[str],
    person_rule: PersonRule | None = None,
) -> tuple[ProjectSnapshot, MaskingStats, set[str]]:
    """
    Применяет маскирование к содержимому файлов снимка.

    Имена файлов и каталогов не маскируются: структура проекта остаётся
    читаемой, а скрываются только данные внутри файлов.

    Плейсхолдеры, которые уже стоят в исходных файлах:
    - ожидающие заполнения (``pending``) остаются как есть и отмечаются
      в карте как используемые, чтобы очистка их не удалила;
    - остальные — это буквальный текст (пример в документации); они
      экранируются в ``__MASK_LITERAL_NN__``.

    Args:
        snapshot: исходный снимок проекта.
        mask_map: карта маскирования.
        mask_terms: пользовательские термины из настроек.
        pending: плейсхолдеры, ожидающие заполнения.
        person_rule: настройки маскирования ФИО (None — ФИО не маскируются).

    Returns:
        tuple: замаскированный снимок, статистика и ожидающие плейсхолдеры,
            которые ещё встречаются в файлах.
    """
    term_rules = compile_term_rules(list(mask_terms))
    stats = MaskingStats()
    still_pending: set[str] = set()

    masked_files: list[CollectedFile] = []
    for file in snapshot.files:
        existing = [p for p in PLACEHOLDER_RE.findall(file.text) if p in pending]
        if existing:
            still_pending.update(existing)
            mask_map.mark_used(existing)
        escaped = escape_literal_placeholders(file.text, mask_map, pending, stats)
        masked_text, _ = mask_text(escaped, mask_map, term_rules, stats, person_rule)
        masked_files.append(CollectedFile(rel_path=file.rel_path, text=masked_text))

    masked_snapshot = ProjectSnapshot(
        root_name=snapshot.root_name,
        tree=snapshot.tree,
        files=tuple(masked_files),
    )

    return masked_snapshot, stats, still_pending


def _print_masking_stats(
    stats: MaskingStats, pruned: int, saved: bool, mask_map_path: Path
) -> None:
    """
    Печатает сводку по маскированию.

    Args:
        stats: статистика замен.
        pruned: количество удалённых неиспользуемых записей карты.
        saved: была ли карта записана на диск.
        mask_map_path: путь к файлу карты.
    """
    if stats.total == 0:
        print("[i] Маскирование: совпадений не найдено.")
    else:
        print(f"[i] Маскирование: {stats.total} замен.")
        for kind, count in sorted(stats.replacements.items()):
            print(f"   - {kind}: {count}")

    if pruned:
        print(f"   Удалено неиспользуемых записей карты: {pruned}")
    if saved:
        print(f"   Карта маскирования обновлена: {mask_map_path}")


def command_md(args: argparse.Namespace) -> int:
    """
    Выполняет команду ``md``: собирает markdown-контекст проекта.

    Порядок работы:
    - проверяет базовую директорию
    - если проект не настроен — создаёт файлы настроек и останавливается
    - загружает настройки (проект + глобальный конфиг)
    - выполняет предварительное сканирование и проверяет объём
    - собирает снимок проекта и при включённом маскировании скрывает данные
    - при включённом маскировании обновляет карту, затем записывает результат

    Args:
        args: разобранные аргументы командной строки.

    Returns:
        int: код возврата процесса (0 — успех, 1 — ошибка).
    """
    base_dir = _resolve_base_dir(args.base)
    if base_dir is None:
        return EXIT_ERROR

    if not get_project_config_path(base_dir).exists():
        _run_init(base_dir)
        print(
            f"[OK] Проект настроен. Проверьте .repoport/{CONFIG_FILE_NAME} и "
            f".repoport/{PROMPT_FILE_NAME}, затем запустите repoport ещё раз."
        )
        return EXIT_OK


    try:
        restore_info = load_restore_info(base_dir)
        pending = load_pending(base_dir)
        settings = load_settings(base_dir, restored=restore_info is not None)
    except (ConfigError, StateFormatError) as error:
        print(f"[ОШИБКА] {error}", file=sys.stderr)
        return EXIT_ERROR

    if not (get_config_dir(base_dir) / PROMPT_FILE_NAME).exists():
        print(
            f"[ВНИМАНИЕ] Файл {PROMPT_FILE_NAME} отсутствует — контекст будет без промпта."
        )

    forced_files = restore_info.files if restore_info is not None else frozenset()
    output_file = _resolve_output_path(base_dir, args.output)
    file_filter = _exclude_output(
        FileFilter.from_settings(base_dir, settings, forced_files), output_file
    )

    summary = scan_project(base_dir, file_filter)
    print_scan_summary(summary)

    if summary.total_size_bytes > SCAN_SIZE_WARNING_BYTES:
        print(
            "[ОШИБКА] Генерация контекста остановлена: суммарный объём файлов "
            "превышает допустимый порог.",
            file=sys.stderr,
        )
        print_size_hints(summary)
        print("После обновления настроек повторите запуск.")
        return EXIT_ERROR

    try:
        mask_map = MaskMap.load(get_mask_map_path(base_dir))
    except MaskMapFormatError as error:
        print(f"[ОШИБКА] {error}", file=sys.stderr)
        return EXIT_ERROR

    try:
        snapshot = collect_project(base_dir, file_filter)
    except UndecodableFileError as error:
        print(f"[ОШИБКА] {error}", file=sys.stderr)
        print(
            "Файл не читается как utf-8. Исключите его в [ignore].rules файла "
            f".repoport/{CONFIG_FILE_NAME} или сохраните в utf-8 и повторите запуск.",
            file=sys.stderr,
        )
        return EXIT_ERROR

    if settings.mask_enabled:
        person_rule = compile_person_rule(
            settings.mask_persons, settings.mask_persons_ignore
        )
        masked_snapshot, stats, still_pending = _mask_snapshot(
            snapshot, mask_map, settings.mask_terms, pending, person_rule
        )
        # Карта сохраняется раньше контекста: иначе при сбое записи карты
        # в контексте окажутся плейсхолдеры, которые нельзя восстановить.
        pruned = mask_map.prune_unused()
        saved = mask_map.save()
    else:
        masked_snapshot = snapshot
        stats = MaskingStats()
        still_pending = {
            placeholder
            for file in snapshot.files
            for placeholder in PLACEHOLDER_RE.findall(file.text)
            if placeholder in pending
        }
        print("[i] Маскирование отключено ([mask].enabled = false).")
    if still_pending:
        print(
            f"[i] Плейсхолдеров без значений в файлах: {len(still_pending)} — остаются как есть "
            "(при необходимости заполните .repoport/mask_map.json и выполните repoport -a)."
        )

    context_id = compute_context_id(
        [(file.rel_path, file.text) for file in masked_snapshot.files]
    )
    now = datetime.now()
    meta = {
        "date": now.strftime("%d.%m.%Y"),
        "time": now.strftime("%H:%M"),
        "id": context_id,
    }
    if restore_info is not None and restore_info.base:
        meta["base"] = restore_info.base

    content = render_markdown(
        masked_snapshot, prompt_header=load_prompt_header(base_dir), meta=meta
    )

    save_pending(base_dir, still_pending)
    save_snapshot(
        base_dir,
        Snapshot(
            context_id=context_id,
            files={file.rel_path: sha256_text(file.text) for file in snapshot.files},
            counters=dict(mask_map.counters),
        ),
    )

    output_file.parent.mkdir(parents=True, exist_ok=True)
    # Запись байтами: на Windows write_text превращает \n в \r\n, и контекст
    # отличался бы от собранного на macOS/Linux (newline= есть только с 3.10).
    output_file.write_bytes(content.encode("utf-8"))

    if settings.mask_enabled:
        _print_masking_stats(stats, pruned, saved, mask_map.path)

    print(f"[OK] Контекст записан в {output_file}")
    print(f"   Идентификатор выгрузки: {context_id}")
    return EXIT_OK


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
        parsed = load_context(context_path)
    except ContextFormatError as error:
        print(f"[ОШИБКА] Файл {context_path} не разобран: {error}", file=sys.stderr)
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

    try:
        total, _ = write_placeholder_template(report.destination, parsed)
    except MaskMapFormatError as error:
        print(f"[ОШИБКА] {error}", file=sys.stderr)
        return EXIT_ERROR

    if total:
        map_path = get_mask_map_path(report.destination)
        print(
            f"[i] Плейсхолдеров в файлах: {total}. Впишите значения в {map_path}\n"
            f"   и выполните: repoport -a {report.destination}"
        )
    return EXIT_OK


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
            f"[ОШИБКА] Нет файла {map_path}. Он создаётся командой repoport -r "
            "при восстановлении проекта из контекста.",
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
        print(f"[ОШИБКА] {error}", file=sys.stderr)
        return EXIT_ERROR

    if not pending:
        print("[i] Нет плейсхолдеров, ожидающих заполнения.")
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
        print(f"[ОШИБКА] {error}", file=sys.stderr)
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
        print(
            f"[OK] Подставлено значений: {report.replacements}, изменено файлов: {report.files_changed}"
        )
    elif not report.unfilled and not report.unknown:
        print("[i] Ожидающих плейсхолдеров в файлах проекта не найдено.")

    if report.unfilled:
        print(
            f"[i] Не заполнено в {map_path.name}: {len(report.unfilled)} — остались в файлах:"
        )
        for placeholder, rel_path in sorted(report.unfilled.items()):
            print(f"   {placeholder}  ({rel_path})")

    if report.unknown:
        print(f"[ВНИМАНИЕ] Плейсхолдеров нет в {map_path.name}: {len(report.unknown)}:")
        for placeholder, rel_path in sorted(report.unknown.items()):
            print(f"   {placeholder}  ({rel_path})")

    return EXIT_OK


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
        parsed = load_context(context_path)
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
            f"снимок выгрузки {parsed.base_id} не найден в .repoport/snapshots/"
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
            "Впишите их в .repoport/mask_map.json и выполните repoport -a:"
        )
        for placeholder, (rel_path, line) in sorted(report.new_placeholders.items()):
            print(f"   {placeholder}  {rel_path}:{line}")

    if changed:
        print("   Проверьте изменения: git diff")
    return EXIT_OK


def _configure_utf8_output() -> None:
    """Настраивает UTF-8 для стандартного вывода и ошибок, если потоки это позволяют."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass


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
        parser.error(f"{' и '.join(modes)} нельзя использовать вместе")
    if modes and args.command:
        parser.error(f"{modes[0]} нельзя совмещать с командой {args.command}")
    if (args.dest or args.force) and not (args.restore or args.sync):
        parser.error("--dest и --force работают только вместе с -r или -s")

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


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
