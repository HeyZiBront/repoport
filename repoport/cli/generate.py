"""Обработчики инициализации настроек и генерации Markdown-контекста."""

from __future__ import annotations

import argparse
import dataclasses
import sys
from datetime import datetime
from pathlib import Path

from repoport import CONFIG_DIR_NAME, PROJECT_NAME
from repoport.cli.common import EXIT_ERROR, EXIT_OK, _resolve_base_dir
from repoport.context.render import render_diff_markdown, render_markdown
from repoport.masking import (
    HostRule,
    MaskingStats,
    MaskMap,
    MaskMapFormatError,
    PersonRule,
    UrlIgnoreRule,
    compile_host_rules,
    compile_person_rule,
    compile_term_rules,
    compile_url_ignore,
    mask_text,
)
from repoport.masking.engine import escape_literal_placeholders
from repoport.masking.mask_map import PLACEHOLDER_RE
from repoport.project.collector import (
    CollectedFile,
    ProjectSnapshot,
    UndecodableFileError,
    collect_project,
    select_snapshot_files,
)
from repoport.project.config import (
    CONFIG_FILE_NAME,
    DEFAULT_OUTPUT_FILE_NAME,
    PROMPT_FILE_NAME,
    ConfigError,
    get_config_dir,
    get_global_config_path,
    get_mask_map_path,
    get_project_config_path,
    init_global,
    init_project,
    load_settings,
)
from repoport.project.ignores import FileFilter
from repoport.project.prompts import DEFAULT_PROMPT_NAME, PromptError, load_prompt_header
from repoport.project.scanner import (
    SCAN_SIZE_WARNING_BYTES,
    print_scan_summary,
    print_size_hints,
    scan_project,
)
from repoport.transfer.state import (
    RestoreInfo,
    Snapshot,
    StateFormatError,
    compute_context_id,
    compute_diff_id,
    load_pending,
    load_restore_info,
    save_pending,
    save_restore_info,
    save_snapshot,
    sha256_text,
)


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
    url_ignore: UrlIgnoreRule | None = None,
    secret_ignore: frozenset[str] | None = None,
    host_rule: HostRule | None = None,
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
        url_ignore: белый список URL, которые не маскируются.
        secret_ignore: значения, которые не считаются секретами.
        host_rule: скомпилированные шаблоны hostname.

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
        masked_text, _ = mask_text(
            escaped,
            mask_map,
            term_rules,
            stats,
            person_rule,
            url_ignore,
            secret_ignore,
            host_rule=host_rule,
        )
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
        stats: количество замен по типам.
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
    Выполняет команду ``md``: собирает полный контекст или накопительный diff.

    Порядок работы:
    - проверяет базовую директорию
    - если проект не настроен — создаёт файлы настроек и останавливается
    - загружает настройки (проект + глобальный конфиг) и проверяет baseline на Б
    - выполняет предварительное сканирование и проверяет объём
    - собирает снимок проекта и при включённом маскировании скрывает данные
    - на А записывает полный контекст, на Б — diff от baseline после ``-r``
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
            f"[OK] Проект настроен. Проверьте {CONFIG_DIR_NAME}/{CONFIG_FILE_NAME} и "
            f"{CONFIG_DIR_NAME}/{PROMPT_FILE_NAME}, затем запустите {PROJECT_NAME} ещё раз."
        )
        return EXIT_OK

    try:
        restore_info = load_restore_info(base_dir)
        if restore_info is not None:
            if not restore_info.base:
                print(
                    "[ОШИБКА] Невозможно создать diff: в сведениях о восстановлении "
                    "отсутствует идентификатор базовой выгрузки.",
                    file=sys.stderr,
                )
                return EXIT_ERROR
            if not restore_info.files or not restore_info.hashes:
                print(
                    "[ОШИБКА] Невозможно создать diff: сведения о восстановлении не "
                    "содержат согласованных базовых хешей. Повторите восстановление из "
                    "исходного полного контекста текущей версией.",
                    file=sys.stderr,
                )
                return EXIT_ERROR
        pending = load_pending(base_dir)
        settings = load_settings(base_dir, restored=restore_info is not None)
        prompt_header = (
            load_prompt_header(base_dir, args.prompt)
            if restore_info is None or args.prompt
            else ""
        )
    except (ConfigError, PromptError, StateFormatError) as error:
        print(f"[ОШИБКА] {error}", file=sys.stderr)
        return EXIT_ERROR

    if (restore_info is None or args.prompt) and args.prompt in ("", DEFAULT_PROMPT_NAME) and not (
        get_config_dir(base_dir) / PROMPT_FILE_NAME
    ).exists():
        print(
            f"[ВНИМАНИЕ] Файл {PROMPT_FILE_NAME} отсутствует — контекст будет без промпта."
        )

    forced_files = (
        restore_info.files | restore_info.touched_files
        if restore_info is not None
        else frozenset()
    )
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
            f"{CONFIG_DIR_NAME}/{CONFIG_FILE_NAME} или сохраните в utf-8 и повторите запуск.",
            file=sys.stderr,
        )
        return EXIT_ERROR

    changed_paths: frozenset[str] = frozenset()
    deleted_paths: frozenset[str] = frozenset()
    touched_paths: frozenset[str] = frozenset()
    if restore_info is not None:
        current_hashes = {
            file.rel_path: sha256_text(file.text) for file in snapshot.files
        }
        current_paths = set(current_hashes)
        candidate_paths = restore_info.files | current_paths
        diverged_paths = frozenset(
            path
            for path in candidate_paths
            if restore_info.hashes.get(path) != current_hashes.get(path)
        )
        # Touched-пути сохраняются до нового restore: их актуальные операции
        # компенсируют любой ранее применённый diff, даже при пропуске промежуточных.
        touched_paths = restore_info.touched_files | diverged_paths
        changed_paths = frozenset(current_paths & touched_paths)
        deleted_paths = touched_paths - current_paths

    if settings.mask_enabled:
        person_rule = compile_person_rule(
            settings.mask_persons, settings.mask_persons_ignore
        )
        url_ignore = compile_url_ignore(settings.mask_urls_ignore)
        host_rule = compile_host_rules(settings.mask_hosts)
        masked_snapshot, stats, still_pending = _mask_snapshot(
            snapshot,
            mask_map,
            settings.mask_terms,
            pending,
            person_rule,
            url_ignore,
            secret_ignore=frozenset(settings.mask_secrets_ignore),
            host_rule=host_rule,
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
            f"(при необходимости заполните {CONFIG_DIR_NAME}/mask_map.json и выполните {PROJECT_NAME} -a)."
        )

    now = datetime.now()
    meta = {
        "date": now.strftime("%d.%m.%Y"),
        "time": now.strftime("%H:%M"),
    }
    if restore_info is None:
        context_id = compute_context_id(
            [(file.rel_path, file.text) for file in masked_snapshot.files]
        )
        meta["id"] = context_id
        content = render_markdown(masked_snapshot, prompt_header=prompt_header, meta=meta)
    else:
        diff_snapshot = select_snapshot_files(masked_snapshot, changed_paths)
        context_id = compute_diff_id(
            restore_info.base,
            [(file.rel_path, file.text) for file in diff_snapshot.files],
            deleted_paths,
        )
        meta["id"] = context_id
        meta["base"] = restore_info.base
        meta["mode"] = "diff"
        content = render_diff_markdown(
            diff_snapshot, deleted_paths, prompt_header=prompt_header, meta=meta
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
    if restore_info is not None:
        save_restore_info(
            base_dir,
            RestoreInfo(
                base=restore_info.base,
                files=restore_info.files,
                hashes=restore_info.hashes,
                touched_files=touched_paths,
            ),
        )

    output_file.parent.mkdir(parents=True, exist_ok=True)
    # Запись байтами: на Windows write_text превращает \n в \r\n, и контекст
    # отличался бы от собранного на macOS/Linux (newline= есть только с 3.10).
    output_file.write_bytes(content.encode("utf-8"))

    if settings.mask_enabled:
        _print_masking_stats(stats, pruned, saved, mask_map.path)

    if restore_info is None:
        print(f"[OK] Контекст записан в {output_file}")
        print(f"   Идентификатор выгрузки: {context_id}")
    else:
        print(f"[OK] Diff записан в {output_file}")
        print(f"   Идентификатор выгрузки: {context_id}")
        print(
            f"   Файлов с содержимым: {len(changed_paths)}, "
            f"удалённых файлов: {len(deleted_paths)}"
        )
    return EXIT_OK
