"""
Предварительное сканирование проекта перед генерацией контекста.

Назначение:
- оценить суммарный объём файлов, попадающих в контекст
- показать топ расширений и каталогов по суммарному размеру
- показать, какие расширения отсеял белый список ``[include]``
- дать CLI возможность остановить генерацию, если объём слишком большой

Сканирование не читает содержимое файлов — только метаданные.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from repoport import CONFIG_DIR_NAME
from repoport.project.config import CONFIG_FILE_NAME
from repoport.project.ignores import FileFilter

SCAN_SIZE_WARNING_BYTES = 15 * 1024 * 1024

NO_EXTENSION = "<no_ext>"
ROOT_FILES = "<корень>"
TOP_LIMIT = 5

#: Подсказки показываются только для позиций, занимающих заметную долю объёма.
HINT_MIN_SHARE = 0.05


@dataclass(frozen=True)
class ExtensionStat:
    """
    Статистика по расширению файлов.

    Attributes:
        extension: расширение в нижнем регистре либо '<no_ext>'.
        files_count: количество файлов с этим расширением.
        total_size_bytes: суммарный размер файлов в байтах.
    """

    extension: str
    files_count: int
    total_size_bytes: int


@dataclass(frozen=True)
class DirectoryStat:
    """
    Статистика по каталогу верхнего уровня.

    Attributes:
        name: имя каталога либо '<корень>' для файлов в корне проекта.
        files_count: количество файлов, попадающих в контекст.
        total_size_bytes: их суммарный размер в байтах.
    """

    name: str
    files_count: int
    total_size_bytes: int


@dataclass(frozen=True)
class ProjectScanSummary:
    """
    Результат предварительного сканирования проекта.

    Attributes:
        total_files: количество файлов, попадающих в контекст.
        total_size_bytes: их суммарный размер в байтах.
        top_extensions: топ расширений по суммарному размеру.
        top_directories: топ каталогов верхнего уровня по суммарному размеру.
        skipped_files: количество файлов, отсеянных белым списком.
        skipped_extensions: самые частые расширения среди отсеянных файлов.
    """

    total_files: int
    total_size_bytes: int
    top_extensions: list[ExtensionStat]
    top_directories: list[DirectoryStat]
    skipped_files: int
    skipped_extensions: list[ExtensionStat]


def normalize_extension(path: Path) -> str:
    """
    Возвращает нормализованное расширение файла.

    Args:
        path: путь к файлу.

    Returns:
        str: расширение в нижнем регистре либо '<no_ext>'.
    """
    return path.suffix.lower() if path.suffix else NO_EXTENSION


def format_size(size_bytes: int) -> str:
    """
    Форматирует размер в человекочитаемом виде.

    Args:
        size_bytes: размер в байтах.

    Returns:
        str: размер в B, KB, MB или GB.
    """
    if size_bytes >= 1024**3:
        return f"{size_bytes / 1024**3:.2f} GB"
    if size_bytes >= 1024**2:
        return f"{size_bytes / 1024**2:.2f} MB"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.2f} KB"
    return f"{size_bytes} B"


def _file_size(path: Path) -> int:
    """
    Возвращает размер файла, не падая на ошибках доступа.

    Args:
        path: путь к файлу.

    Returns:
        int: размер в байтах либо 0, если размер получить не удалось.
    """
    try:
        return path.stat().st_size
    except OSError:
        return 0


def scan_project(base_dir: Path, file_filter: FileFilter) -> ProjectScanSummary:
    """
    Выполняет предварительное сканирование проекта.

    Args:
        base_dir: корень проекта.
        file_filter: фильтр файлов (исключения и белый список).

    Returns:
        ProjectScanSummary: сводка по проекту.
    """
    sizes_by_ext: Counter[str] = Counter()
    counts_by_ext: Counter[str] = Counter()
    sizes_by_dir: Counter[str] = Counter()
    counts_by_dir: Counter[str] = Counter()
    skipped_by_ext: Counter[str] = Counter()
    skipped_sizes_by_ext: Counter[str] = Counter()

    def walk(cur_dir: Path) -> None:
        """
        Рекурсивно обходит каталог и собирает статистику по файлам.

        Args:
            cur_dir: текущий каталог.
        """
        try:
            entries = list(cur_dir.iterdir())
        except OSError:
            return

        for entry in entries:
            if file_filter.is_ignored(entry):
                continue

            if entry.is_dir():
                walk(entry)
                continue

            if not entry.is_file():
                continue

            extension = normalize_extension(entry)
            size = _file_size(entry)

            if not file_filter.is_included(entry):
                skipped_by_ext[extension] += 1
                skipped_sizes_by_ext[extension] += size
                continue

            sizes_by_ext[extension] += size
            counts_by_ext[extension] += 1

            parts = entry.relative_to(base_dir).parts
            top_dir = parts[0] if len(parts) > 1 else ROOT_FILES
            sizes_by_dir[top_dir] += size
            counts_by_dir[top_dir] += 1

    walk(base_dir)

    top_extensions = [
        ExtensionStat(extension, counts_by_ext[extension], size)
        for extension, size in sizes_by_ext.most_common(TOP_LIMIT)
    ]
    top_directories = [
        DirectoryStat(name, counts_by_dir[name], size)
        for name, size in sizes_by_dir.most_common(TOP_LIMIT)
    ]
    skipped_extensions = [
        ExtensionStat(extension, count, skipped_sizes_by_ext[extension])
        for extension, count in skipped_by_ext.most_common(TOP_LIMIT)
    ]

    return ProjectScanSummary(
        total_files=sum(counts_by_ext.values()),
        total_size_bytes=sum(sizes_by_ext.values()),
        top_extensions=top_extensions,
        top_directories=top_directories,
        skipped_files=sum(skipped_by_ext.values()),
        skipped_extensions=skipped_extensions,
    )


def print_scan_summary(summary: ProjectScanSummary) -> None:
    """
    Печатает краткую сводку по результатам сканирования.

    Args:
        summary: результат предварительного сканирования.
    """
    print("[ИНФО]: Предварительная оценка проекта:")
    print(f"  Файлов в контексте: {summary.total_files}")
    print(f"  Суммарный размер: {format_size(summary.total_size_bytes)}")

    if summary.top_extensions:
        print("  Крупнейшие расширения по размеру:")
        for item in summary.top_extensions:
            print(
                f"    - {item.extension}: {format_size(item.total_size_bytes)} "
                f"({item.files_count})"
            )

    if summary.skipped_files:
        print(f"  Не входят в белый список [include]: {summary.skipped_files}")
        for item in summary.skipped_extensions:
            print(f"    - {item.extension}: {item.files_count}")


def print_size_hints(summary: ProjectScanSummary) -> None:
    """
    Печатает подсказки, как уменьшить объём контекста.

    Args:
        summary: результат предварительного сканирования.
    """
    min_size = summary.total_size_bytes * HINT_MIN_SHARE
    print(
        f"[ИНФО]: Как уменьшить объём контекста в "
        f"{CONFIG_DIR_NAME}/{CONFIG_FILE_NAME}:"
    )

    directories = [
        item
        for item in summary.top_directories
        if item.name != ROOT_FILES and item.total_size_bytes >= min_size
    ]
    if directories:
        print("  Исключите тяжёлые каталоги в [ignore].rules:")
        for item in directories:
            print(
                f'    - "{item.name}": {format_size(item.total_size_bytes)} '
                f"({item.files_count})"
            )

    extensions = [
        item
        for item in summary.top_extensions
        if item.extension != NO_EXTENSION and item.total_size_bytes >= min_size
    ]
    if extensions:
        print(
            "  Уберите расширения из [include].extensions "
            "или исключите их в [ignore].rules:"
        )
        for item in extensions:
            print(
                f'    - "*{item.extension}": {format_size(item.total_size_bytes)} '
                f"({item.files_count})"
            )
