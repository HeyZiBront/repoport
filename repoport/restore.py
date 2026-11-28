"""
Восстановление проекта из markdown-контекста.

Разбирает файл, созданный командой ``repoport md``, и раскладывает файлы
проекта по путям. Формат секций описан в ``render_md.py``.

Свойства:

- восстановление побайтово точное: табуляция, пустые строки в конце файла,
  ``\\r\\n`` и отсутствие перевода строки в конце сохраняются;
- плейсхолдеры маскирования (``__MASK_URL_01__``) остаются как есть —
  исходных значений на другой машине нет. Для них создаётся шаблон
  ``.repoport/mask_map.json`` с пустыми значениями: пользователь вписывает
  значения, а ``repoport -a`` подставляет их в файлы;
- файл из контекста не может быть записан за пределы папки назначения:
  абсолютные пути и ``..`` отвергаются;
- дерево проекта из того же файла используется для сверки: файлы, которые
  есть в дереве, но не имеют секции (и наоборот), попадают в предупреждения.

Контексты версии 1.0.0 (до появления пометки ``no-eol``) тоже читаются:
каждый файл в них восстанавливается с одним переводом строки в конце.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from repoport.config import get_mask_map_path
from repoport.masking.mask_map import PLACEHOLDER_RE, MaskMap
from repoport.state import RestoreInfo, load_pending, save_pending, save_restore_info
from repoport.render_md import (
    FILE_HEADER_PREFIX,
    FILES_HEADER,
    META_PREFIX,
    META_SUFFIX,
    NO_EOL_MARKER,
    TREE_FENCE_CLOSE,
    TREE_FENCE_OPEN,
    TREE_HEADER_PREFIX,
)

LEGACY_TREE_HEADER_PREFIX = "## Древо проекта "
LEGACY_FILES_HEADER = "## Содержимое файлов:"
TREE_HEADER_PREFIXES = (TREE_HEADER_PREFIX, LEGACY_TREE_HEADER_PREFIX)
FILES_HEADERS = (FILES_HEADER, LEGACY_FILES_HEADER)

_OPEN_FENCE_RE = re.compile(r"(?P<fence>`{3,})(?P<info>[^`]*)")
_TREE_LINE_RE = re.compile(r"(?P<prefix>(?:│   |    )*)(?:├── |└── )(?P<name>.+)")


class ContextFormatError(Exception):
    """Файл не похож на контекст repoport или повреждён."""


class UnsafePathError(Exception):
    """Путь файла в контексте ведёт за пределы папки назначения."""


class DestinationNotEmptyError(Exception):
    """Папка назначения не пуста, а перезапись не разрешена."""


@dataclass(frozen=True)
class RestoredFile:
    """
    Файл, извлечённый из контекста.

    Attributes:
        rel_path: относительный путь в POSIX-виде.
        text: содержимое файла.
    """

    rel_path: str
    text: str


@dataclass(frozen=True)
class ParsedContext:
    """
    Результат разбора контекста.

    Attributes:
        root_name: имя проекта из заголовка дерева.
        files: файлы в порядке следования секций.
        tree_files: пути файлов, перечисленных в дереве.
        meta: служебные данные выгрузки (``id``, ``base``); пусто для
            контекстов без служебной строки.
    """

    root_name: str
    files: tuple[RestoredFile, ...]
    tree_files: frozenset[str]
    meta: dict[str, str] = field(default_factory=dict)

    @property
    def context_id(self) -> str:
        """Идентификатор выгрузки либо пустая строка."""
        return self.meta.get("id", "")

    @property
    def base_id(self) -> str:
        """Идентификатор выгрузки-основы (для контекста с машины Б) либо пустая строка."""
        return self.meta.get("base", "")


@dataclass
class RestoreReport:
    """
    Итог восстановления.

    Attributes:
        destination: папка, в которую восстановлен проект.
        written: количество записанных файлов.
        placeholders: количество плейсхолдеров маскирования в файлах.
        warnings: расхождения между деревом и секциями.
    """

    destination: Path
    written: int = 0
    placeholders: int = 0
    warnings: list[str] = field(default_factory=list)


def _strip_cr(line: str) -> str:
    """
    Убирает завершающий ``\\r`` у служебной строки.

    Нужен, если файл контекста по дороге был сконвертирован в CRLF.

    Args:
        line: строка без ``\\n``.

    Returns:
        str: строка без завершающего ``\\r``.
    """
    return line[:-1] if line.endswith("\r") else line


def _parse_tree(lines: list[str]) -> frozenset[str]:
    """
    Извлекает пути файлов из псевдографического дерева.

    Узел считается каталогом, если следующая строка глубже его.

    Args:
        lines: строки дерева без ограды.

    Returns:
        frozenset[str]: относительные пути файлов.
    """
    parsed: list[tuple[int, str]] = []
    for line in lines:
        match = _TREE_LINE_RE.fullmatch(line)
        if match is None:
            continue
        parsed.append((len(match.group("prefix")) // 4, match.group("name")))

    files: set[str] = set()
    stack: list[str] = []
    for index, (depth, name) in enumerate(parsed):
        del stack[depth:]
        stack.append(name)
        next_depth = parsed[index + 1][0] if index + 1 < len(parsed) else -1
        if next_depth <= depth:
            files.add("/".join(stack))
    return frozenset(files)


def _parse_meta_line(line: str) -> dict[str, str] | None:
    """
    Разбирает служебную строку ``<!-- repoport: ключ=значение … -->``.

    Args:
        line: строка без перевода строки.

    Returns:
        dict[str, str] | None: пары ключ — значение либо None, если строка
            не служебная.
    """
    if not (line.startswith(META_PREFIX) and line.endswith(META_SUFFIX)):
        return None
    body = line[len(META_PREFIX):-len(META_SUFFIX)]
    return dict(pair.split("=", 1) for pair in body.split() if "=" in pair)


def parse_context(text: str) -> ParsedContext:
    """
    Разбирает markdown-контекст.

    Поиск начинается с заголовка дерева, поэтому промпт в начале файла
    на разбор не влияет.

    Args:
        text: содержимое файла контекста.

    Returns:
        ParsedContext: имя проекта, файлы и пути из дерева.

    Raises:
        ContextFormatError: если структура файла не совпадает с форматом.
    """
    lines = text.split("\n")
    count = len(lines)

    # 1. Заголовок дерева: "## Project tree X:", пустая строка, "```text".
    index = 0
    root_name = ""
    while index < count:
        line = _strip_cr(lines[index])
        header_prefix = next(
            (prefix for prefix in TREE_HEADER_PREFIXES if line.startswith(prefix)),
            None,
        )
        if (
            header_prefix is not None
            and line.endswith(":")
            and index + 2 < count
            and _strip_cr(lines[index + 2]) == TREE_FENCE_OPEN
        ):
            root_name = line[len(header_prefix):-1]
            break
        index += 1
    if not root_name:
        raise ContextFormatError("не найден заголовок «## Project tree …:» с деревом.")

    # Служебная строка — первая непустая строка файла. В контекстах,
    # созданных раньше, она стояла непосредственно перед деревом.
    meta: dict[str, str] = {}
    first_line = next((_strip_cr(line) for line in lines if _strip_cr(line)), "")
    candidates = [first_line] + [
        _strip_cr(line) for line in reversed(lines[:index]) if _strip_cr(line)
    ][:1]
    for candidate in candidates:
        parsed_meta = _parse_meta_line(candidate)
        if parsed_meta is not None:
            meta = parsed_meta
            break

    # 2. Дерево до закрывающей ограды.
    index += 3
    tree_start = index
    while index < count and _strip_cr(lines[index]) != TREE_FENCE_CLOSE:
        index += 1
    if index >= count:
        raise ContextFormatError("дерево проекта не закрыто оградой ```.")
    tree_files = _parse_tree([_strip_cr(line) for line in lines[tree_start:index]])
    index += 1

    # 3. Заголовок раздела с файлами.
    while index < count and not _strip_cr(lines[index]):
        index += 1
    if index >= count or _strip_cr(lines[index]) not in FILES_HEADERS:
        raise ContextFormatError(f"строка {index + 1}: ожидался заголовок «{FILES_HEADER}».")
    index += 1

    # 4. Секции файлов.
    header_prefix = f"{FILE_HEADER_PREFIX}{root_name}/"
    files: list[RestoredFile] = []
    while True:
        while index < count and not _strip_cr(lines[index]):
            index += 1
        if index >= count:
            break

        header = _strip_cr(lines[index])
        if not header.startswith(header_prefix):
            raise ContextFormatError(
                f"строка {index + 1}: ожидался заголовок файла «{header_prefix}…», "
                f"найдено: {header[:80]!r}"
            )
        rel_path = header[len(header_prefix):]

        fence_index = index + 2
        opening = _OPEN_FENCE_RE.fullmatch(_strip_cr(lines[fence_index])) if fence_index < count else None
        if opening is None or _strip_cr(lines[index + 1]):
            raise ContextFormatError(
                f"строка {index + 1}: после заголовка {rel_path} ожидались пустая строка и ограда ```."
            )
        fence = opening.group("fence")
        no_eol = NO_EOL_MARKER in opening.group("info").split()

        body_start = fence_index + 1
        body_end = body_start
        while body_end < count and _strip_cr(lines[body_end]) != fence:
            body_end += 1
        if body_end >= count:
            raise ContextFormatError(f"строка {fence_index + 1}: блок файла {rel_path} не закрыт.")

        body_lines = lines[body_start:body_end]
        content = "\n".join(body_lines) + "\n" if body_lines else ""
        if no_eol and content.endswith("\n"):
            content = content[:-1]

        files.append(RestoredFile(rel_path=rel_path, text=content))
        index = body_end + 1

    if not files:
        raise ContextFormatError("в контексте нет ни одного файла.")

    return ParsedContext(root_name=root_name, files=tuple(files), tree_files=tree_files, meta=meta)


def safe_target(destination: Path, rel_path: str) -> Path:
    """
    Вычисляет путь файла внутри папки назначения.

    Args:
        destination: папка назначения (абсолютный путь).
        rel_path: относительный путь из контекста.

    Returns:
        Path: абсолютный путь файла.

    Raises:
        UnsafePathError: если путь абсолютный, содержит ``..``, обратный
            слэш, диск Windows или иным способом выходит за пределы папки.
    """
    posix = PurePosixPath(rel_path)
    if (
        not rel_path
        or "\\" in rel_path
        or posix.is_absolute()
        or any(part in ("", ".", "..") for part in rel_path.split("/"))
        or ":" in posix.parts[0]
    ):
        raise UnsafePathError(f"недопустимый путь файла в контексте: {rel_path!r}")

    target = (destination / Path(*posix.parts)).resolve()
    if not target.is_relative_to(destination.resolve()):
        raise UnsafePathError(f"путь выходит за пределы папки назначения: {rel_path!r}")
    return target


def restore_project(parsed: ParsedContext, destination: Path, force: bool = False) -> RestoreReport:
    """
    Записывает файлы из разобранного контекста в папку назначения.

    Поведение:
    - все пути проверяются до записи первого файла;
    - непустая папка назначения допускается только с ``force=True``;
      в этом случае файлы из контекста перезаписываются, остальные файлы
      в папке не трогаются;
    - содержимое записывается побайтово, без преобразования переводов строк.

    Args:
        parsed: разобранный контекст.
        destination: папка назначения.
        force: разрешить запись в непустую папку.

    Returns:
        RestoreReport: итог восстановления.

    Raises:
        UnsafePathError: если какой-либо путь небезопасен.
        DestinationNotEmptyError: если папка не пуста, а force не задан.
    """
    destination = destination.expanduser().resolve()
    targets = [(safe_target(destination, file.rel_path), file) for file in parsed.files]

    if destination.exists() and any(destination.iterdir()) and not force:
        raise DestinationNotEmptyError(
            f"папка {destination} не пуста. Укажите другую через --dest "
            "или разрешите перезапись через --force."
        )

    report = RestoreReport(destination=destination)

    section_paths = {file.rel_path for file in parsed.files}
    for missing in sorted(parsed.tree_files - section_paths):
        report.warnings.append(f"файл есть в дереве, но нет его содержимого: {missing}")
    for extra in sorted(section_paths - parsed.tree_files):
        report.warnings.append(f"содержимое есть, но файла нет в дереве: {extra}")

    for target, file in targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(file.text.encode("utf-8"))
        report.written += 1
        report.placeholders += len(PLACEHOLDER_RE.findall(file.text))

    return report


def write_placeholder_template(destination: Path, parsed: ParsedContext) -> tuple[int, int]:
    """
    Создаёт или дополняет ``.repoport/mask_map.json`` пустыми значениями.

    Поведение:
    - в карту попадает каждый плейсхолдер, найденный в восстановленных файлах;
    - уже заполненные значения существующей карты не меняются;
    - счётчики поднимаются до максимальных номеров, чтобы новые значения на
      этой машине не получили занятые номера;
    - все найденные плейсхолдеры отмечаются как ожидающие заполнения
      (``pending.json``) — только их подставляет ``repoport -a``;
    - в ``restore.json`` записываются выгрузка-основа и список
      восстановленных файлов.

    Args:
        destination: папка восстановленного проекта.
        parsed: разобранный контекст.

    Returns:
        tuple[int, int]: (всего плейсхолдеров в файлах, добавлено новых записей).

    Raises:
        MaskMapFormatError: если существующая карта повреждена.
    """
    destination = destination.expanduser().resolve()
    save_restore_info(
        destination,
        RestoreInfo(base=parsed.context_id, files=frozenset(file.rel_path for file in parsed.files)),
    )

    found = sorted({p for file in parsed.files for p in PLACEHOLDER_RE.findall(file.text)})
    if not found:
        return 0, 0

    mask_map = MaskMap.load(get_mask_map_path(destination))
    added = sum(mask_map.ensure_placeholder(placeholder) for placeholder in found)
    mask_map.save()
    save_pending(destination, load_pending(destination) | set(found))
    return len(found), added


def load_context(path: Path) -> ParsedContext:
    """
    Читает и разбирает файл контекста.

    Args:
        path: путь к файлу контекста.

    Returns:
        ParsedContext: разобранный контекст.

    Raises:
        ContextFormatError: если файл не читается как utf-8 или повреждён.
    """
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as error:
        raise ContextFormatError(f"файл не читается как utf-8: {error}") from error
    return parse_context(text)
