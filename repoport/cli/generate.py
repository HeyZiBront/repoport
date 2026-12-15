"""Обработчики инициализации настроек и генерации Markdown-контекста."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from repoport import CONFIG_DIR_NAME, PROJECT_NAME
from repoport.cli.common import EXIT_ERROR, EXIT_OK, _resolve_base_dir
from repoport.context.parser import ContextFormatError
from repoport.context.parts import (
    MANIFEST_FILE_NAME,
    TREE_FILE_NAME,
    ContextBundle,
    _read_manifest,
    manifest_payload,
    render_context_parts,
)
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


def _resolve_output_path(base_dir: Path, output: str, split: bool = False) -> Path:
    """
    Вычисляет путь выходного файла или каталога комплекта.

    Без --output — ``.repoport/context.md`` в одиночном режиме и
    ``.repoport/context/`` при split. Явно заданный путь используется как есть.

    Args:
        base_dir: корень проекта.
        output: значение аргумента --output (может быть пустым).
        split: выбран ли вывод комплектом частей.

    Returns:
        Path: абсолютный путь выходного файла или каталога.
    """
    if not output:
        target = "context" if split else DEFAULT_OUTPUT_FILE_NAME
        return get_config_dir(base_dir) / target

    output_path = Path(output).expanduser()
    if not output_path.is_absolute():
        output_path = (base_dir / output_path).resolve()
    return output_path


def _exclude_output(file_filter: FileFilter, output_file: Path) -> FileFilter:
    """
    Исключает выходной файл или каталог из контекста внутри проекта.

    Иначе при ``--output context.md`` предыдущий контекст попадал бы
    в следующий; то же относится к частям и manifest в выходном каталоге.

    Args:
        file_filter: фильтр файлов проекта.
        output_file: абсолютный путь выходного файла или каталога.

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
        print(f"[ГОТОВО]: Файл создан: {created}")

    global_created = init_global()
    if global_created is not None:
        print(f"[ГОТОВО]: Глобальный конфиг создан: {global_created}")
    else:
        print(f"[ИНФО]: Глобальный конфиг: {get_global_config_path()}")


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
        print("[ИНФО]: Маскирование: совпадений не найдено")
    else:
        print(f"[ИНФО]: Выполнено замен при маскировании: {stats.total}")
        for kind, count in sorted(stats.replacements.items()):
            print(f"    - {kind}: {count}")

    if pruned:
        print(f"  Удалено неиспользуемых записей карты: {pruned}")
    if saved:
        print(f"  Карта маскирования обновлена: {mask_map_path}")


def _write_context_bundle(output_dir: Path, bundle: ContextBundle) -> None:
    """Записывает дерево, части и manifest, затем удаляет устаревшие части."""
    manifest_path = output_dir / MANIFEST_FILE_NAME
    old_part_names: tuple[str, ...] = ()
    if manifest_path.exists():
        old_part_names = tuple(part.name for part in _read_manifest(manifest_path).parts)

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / TREE_FILE_NAME).write_bytes(bundle.tree_text.encode("utf-8"))
    for part in bundle.parts:
        (output_dir / part.filename).write_bytes(part.text.encode("utf-8"))

    payload = json.dumps(
        manifest_payload(bundle), ensure_ascii=False, indent=2, sort_keys=True
    ) + "\n"
    temporary_manifest = output_dir / f"{MANIFEST_FILE_NAME}.tmp"
    temporary_manifest.write_bytes(payload.encode("utf-8"))
    os.replace(temporary_manifest, manifest_path)

    new_part_names = {part.filename for part in bundle.parts}
    for old_name in old_part_names:
        if old_name not in new_part_names:
            (output_dir / old_name).unlink(missing_ok=True)


def _print_bundle_sizes(bundle: ContextBundle) -> None:
    """Печатает размер дерева и частей без учёта manifest."""
    total_chars = len(bundle.tree_text) + sum(len(part.text) for part in bundle.parts)
    total_bytes = len(bundle.tree_text.encode("utf-8")) + sum(
        len(part.text.encode("utf-8")) for part in bundle.parts
    )
    print(f"  Размер контекста: {total_chars} символов, {total_bytes} байт (UTF-8)")
    print(
        f"  Дерево: {len(bundle.tree_text)} символов, "
        f"{len(bundle.tree_text.encode('utf-8'))} байт (UTF-8)"
    )
    print("  Размеры частей:")
    for part in bundle.parts:
        size_bytes = len(part.text.encode("utf-8"))
        print(
            f"    - {part.filename}: {len(part.text)} символов, "
            f"{size_bytes} байт (UTF-8)"
        )
        if len(part.text) > bundle.max_chars:
            print(
                f"[ВНИМАНИЕ]: Превышен лимит части {part.filename}: "
                f"{len(part.text)} символов при лимите {bundle.max_chars}"
            )


def _confirm_diff_generation(assume_yes: bool) -> bool:
    """
    Запрашивает подтверждение генерации diff.

    Args:
        assume_yes: пропустить вопрос при наличии ``--yes``.

    Returns:
        bool: ``True``, если генерацию нужно продолжить.
    """
    if assume_yes:
        return True
    while True:
        try:
            answer = input("Сгенерировать diff? [y/n]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("[ИНФО]: Введите y или n.")


def command_md(args: argparse.Namespace) -> int:
    """
    Выполняет команду ``md``: собирает полный контекст или инкрементальный diff.

    Порядок работы:
    - проверяет базовую директорию
    - если проект не настроен — создаёт файлы настроек и останавливается
    - загружает настройки (проект + глобальный конфиг) и проверяет baseline на Б
    - выполняет предварительное сканирование и проверяет объём
    - собирает снимок проекта и при включённом маскировании скрывает данные
    - на А записывает полный контекст, на Б — diff от предыдущей выгрузки Б
    - при включённом маскировании обновляет карту, затем записывает результат
    - после записи diff переносит baseline Б на его идентификатор и состояние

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
        print("[ГОТОВО]: Проект настроен")
        print(
            f"[ИНФО]: Проверьте {CONFIG_DIR_NAME}/{CONFIG_FILE_NAME} и "
            f"{CONFIG_DIR_NAME}/{PROMPT_FILE_NAME}, затем повторите запуск"
        )
        return EXIT_OK

    try:
        restore_info = load_restore_info(base_dir)
        if restore_info is not None:
            if not restore_info.base:
                print(
                    "[ОШИБКА]: Невозможно создать diff: "
                    "не указан идентификатор базовой выгрузки",
                    file=sys.stderr,
                )
                return EXIT_ERROR
            if restore_info.files and not restore_info.hashes:
                print(
                    "[ОШИБКА]: Невозможно создать diff: "
                    "базовые хеши отсутствуют или несогласованы\n"
                    "  Повторите восстановление из исходного полного контекста текущей версией",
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
        print(f"[ОШИБКА]: {error}", file=sys.stderr)
        return EXIT_ERROR

    if (restore_info is None or args.prompt) and args.prompt in ("", DEFAULT_PROMPT_NAME) and not (
        get_config_dir(base_dir) / PROMPT_FILE_NAME
    ).exists():
        print(
            f"[ВНИМАНИЕ]: Файл не найден: {PROMPT_FILE_NAME}. "
            "Контекст будет создан без промпта"
        )

    forced_files = (
        restore_info.files | restore_info.touched_files
        if restore_info is not None
        else frozenset()
    )
    output_file = _resolve_output_path(base_dir, args.output, settings.context_split)
    if settings.context_split and output_file.resolve() == base_dir:
        print(
            "[ОШИБКА]: Каталог комплекта не должен совпадать "
            f"с корнем проекта: {output_file}\n"
            "  Укажите другой каталог",
            file=sys.stderr,
        )
        return EXIT_ERROR
    if settings.context_split and output_file.is_file():
        print(
            "[ОШИБКА]: При context.split = true выходной путь должен быть каталогом: "
            f"{output_file}",
            file=sys.stderr,
        )
        return EXIT_ERROR
    file_filter = _exclude_output(
        FileFilter.from_settings(base_dir, settings, forced_files), output_file
    )

    summary = scan_project(base_dir, file_filter)
    print_scan_summary(summary)

    if summary.total_size_bytes > SCAN_SIZE_WARNING_BYTES:
        print(
            "[ОШИБКА]: Генерация остановлена: суммарный размер файлов "
            "превышает допустимый порог",
            file=sys.stderr,
        )
        print_size_hints(summary)
        print("  Обновите настройки и повторите запуск")
        return EXIT_ERROR

    try:
        mask_map = MaskMap.load(get_mask_map_path(base_dir))
    except MaskMapFormatError as error:
        print(f"[ОШИБКА]: {error}", file=sys.stderr)
        return EXIT_ERROR

    try:
        snapshot = collect_project(base_dir, file_filter)
    except UndecodableFileError as error:
        print(f"[ОШИБКА]: {error}", file=sys.stderr)
        print(
            "  Исключите файл в [ignore].rules или сохраните его в UTF-8, "
            "затем повторите запуск",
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
        # Старые touched-пути учитываются один раз при переходе с накопительного
        # формата; после успешной генерации baseline становится текущим состоянием.
        touched_paths = restore_info.touched_files | diverged_paths
        changed_paths = frozenset(current_paths & touched_paths)
        deleted_paths = touched_paths - current_paths
        if not touched_paths:
            print("[ИНФО]: Изменений нет: diff не создан")
            return EXIT_OK
        if not _confirm_diff_generation(args.yes):
            print("[ИНФО]: Генерация diff отменена")
            return EXIT_OK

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
        print("[ИНФО]: Маскирование отключено: [mask].enabled = false")
    if still_pending:
        print(f"[ИНФО]: Плейсхолдеры без значений оставлены в файлах: {len(still_pending)}")
        print(
            f"  Заполните {CONFIG_DIR_NAME}/mask_map.json "
            f"и выполните: {PROJECT_NAME} -a"
        )

    now = datetime.now()
    meta = {
        "date": now.strftime("%d.%m.%Y"),
        "time": now.strftime("%H:%M"),
    }
    bundle: ContextBundle | None = None
    content = ""
    try:
        if restore_info is None:
            context_id = compute_context_id(
                [(file.rel_path, file.text) for file in masked_snapshot.files]
            )
            meta["id"] = context_id
            if settings.context_split:
                bundle = render_context_parts(
                    masked_snapshot, prompt_header, meta, settings.context_max_chars
                )
            else:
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
            if settings.context_split:
                bundle = render_context_parts(
                    diff_snapshot,
                    prompt_header,
                    meta,
                    settings.context_max_chars,
                    deleted_paths,
                )
            else:
                content = render_diff_markdown(
                    diff_snapshot, deleted_paths, prompt_header=prompt_header, meta=meta
                )
    except ValueError as error:
        print(f"[ОШИБКА]: {error}", file=sys.stderr)
        return EXIT_ERROR

    save_pending(base_dir, still_pending)
    save_snapshot(
        base_dir,
        Snapshot(
            context_id=context_id,
            files={file.rel_path: sha256_text(file.text) for file in snapshot.files},
            counters=dict(mask_map.counters),
        ),
    )
    try:
        if bundle is not None:
            _write_context_bundle(output_file, bundle)
        else:
            output_file.parent.mkdir(parents=True, exist_ok=True)
            # Запись байтами: на Windows write_text превращает \n в \r\n, и контекст
            # отличался бы от собранного на macOS/Linux (newline= есть только с 3.10).
            output_file.write_bytes(content.encode("utf-8"))
    except (ContextFormatError, OSError) as error:
        print(f"[ОШИБКА]: {error}", file=sys.stderr)
        return EXIT_ERROR

    if restore_info is not None:
        save_restore_info(
            base_dir,
            RestoreInfo(
                base=context_id,
                files=frozenset(current_hashes),
                hashes=current_hashes,
            ),
        )

    if settings.mask_enabled:
        _print_masking_stats(stats, pruned, saved, mask_map.path)

    if bundle is not None:
        label = "Diff" if restore_info is not None else "Контекст"
        print(f"[ГОТОВО]: {label} записан: {output_file}")
        print(f"  Частей: {len(bundle.parts)}")
        print(f"  Идентификатор выгрузки: {context_id}")
        if restore_info is not None:
            print(f"  Файлов с содержимым: {len(changed_paths)}")
            print(f"  Удалённых файлов: {len(deleted_paths)}")
        _print_bundle_sizes(bundle)
    else:
        if restore_info is None:
            print(f"[ГОТОВО]: Контекст записан: {output_file}")
            print(f"  Идентификатор выгрузки: {context_id}")
        else:
            print(f"[ГОТОВО]: Diff записан: {output_file}")
            print(f"  Идентификатор выгрузки: {context_id}")
            print(f"  Файлов с содержимым: {len(changed_paths)}")
            print(f"  Удалённых файлов: {len(deleted_paths)}")
        print(
            f"  Размер контекста: {len(content)} символов, "
            f"{len(content.encode('utf-8'))} байт (UTF-8)"
        )
    return EXIT_OK
