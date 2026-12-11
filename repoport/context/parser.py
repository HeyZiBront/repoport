"""
Разбор Markdown-контекста в модель файлов проекта.

Разбирает файл, созданный командой ``repoport md``, и возвращает имена и
содержимое файлов. Запись на диск и изменение локального состояния выполняет
``transfer.restore``.

Свойства:
- восстановление побайтово точное: табуляция, пустые строки в конце файла,
  ``\r\n`` и отсутствие перевода строки в конце сохраняются;
- дерево проекта из того же файла используется для сверки: в полном контексте
  расхождения могут быть показаны вызывающей стороной как предупреждения,
  а в diff дерево обязано точно совпадать с файловыми секциями;
- diff с ``mode=diff`` содержит обязательные ``id``, ``base`` и отдельный
  раздел явных удалений.

Комплекты из нескольких частей и ``manifest.json`` проверяет и объединяет
``context.parts`` после одиночного разбора каждой части этим модулем.

Контексты версии 1.0.0 (до появления пометки ``no-eol``) тоже читаются:
каждый файл в них восстанавливается с одним переводом строки в конце.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from repoport.context.render import (
    DELETED_HEADER,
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
        tree_files: пути файлов, перечисленные в дереве.
        meta: служебные данные выгрузки (``id``, ``base``); пусто для
            контекстов без служебной строки.
        deleted_files: явно удалённые файлы diff.
    """

    root_name: str
    files: tuple[RestoredFile, ...]
    tree_files: frozenset[str]
    meta: dict[str, str] = field(default_factory=dict)
    deleted_files: frozenset[str] = frozenset()

    @property
    def context_id(self) -> str:
        """Идентификатор выгрузки либо пустая строка."""
        return self.meta.get("id", "")

    @property
    def base_id(self) -> str:
        """Идентификатор выгрузки-основы (для контекста с машины Б) либо пустая строка."""
        return self.meta.get("base", "")

    @property
    def is_diff(self) -> bool:
        """Возвращает True для meta mode=diff."""
        return self.meta.get("mode") == "diff"


def _strip_cr(line: str) -> str:
    """
    Убирает завершающий ``\r`` у служебной строки.

    Нужен, если файл контекста по дороге был сконвертирован в CRLF.

    Args:
        line: строка без ``\n``.

    Returns:
        str: строка без завершающего ``\r``.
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


def parse_tree_text(text: str) -> frozenset[str]:
    """Разбирает строки дерева из отдельного текстового ресурса комплекта."""
    return _parse_tree([_strip_cr(line) for line in text.split("\n")])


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


def _find_external_files_header(lines: list[str], root_name: str) -> int:
    """Находит начало файловых секций части, не входя в их содержимое."""
    file_header = f"{FILE_HEADER_PREFIX}{root_name}/"
    for candidate, line in enumerate(lines):
        if _strip_cr(line) not in FILES_HEADERS:
            continue
        next_index = candidate + 1
        while next_index < len(lines) and not _strip_cr(lines[next_index]):
            next_index += 1
        if next_index == len(lines) or _strip_cr(lines[next_index]).startswith(file_header):
            return candidate
    raise ContextFormatError(f"ожидался заголовок «{FILES_HEADER}».")


def parse_context(
    text: str,
    *,
    root_name: str | None = None,
    embedded_tree: bool = True,
) -> ParsedContext:
    """
    Разбирает markdown-контекст или часть с внешним деревом.

    Поиск начинается с заголовка дерева, поэтому промпт в начале одиночного
    контекста на разбор не влияет. Для части формата 2 дерево запрещено, а имя
    корня передаётся из проверенного manifest.

    Args:
        text: содержимое файла контекста.
        root_name: внешнее имя проекта для части без дерева.
        embedded_tree: требовать и разбирать встроенное дерево; ``False``
            запрещает его и включает разбор части формата 2.

    Returns:
        ParsedContext: имя проекта, файлы и пути из встроенного дерева.

    Raises:
        ContextFormatError: если структура файла не совпадает с форматом.
    """
    lines = text.split("\n")
    count = len(lines)
    external_files_index = -1
    if not embedded_tree:
        if not root_name:
            raise ContextFormatError("для части без дерева требуется внешний root_name.")
        external_files_index = _find_external_files_header(lines, root_name)

    # 1. Заголовок дерева: "## Project tree X:", пустая строка, "```text".
    index = 0
    found_root_name = ""
    search_limit = external_files_index if not embedded_tree else count
    while index < search_limit:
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
            found_root_name = line[len(header_prefix):-1]
            break
        index += 1
    if found_root_name:
        if not embedded_tree:
            raise ContextFormatError("часть формата 2 не должна содержать дерево.")
        if root_name is not None and root_name != found_root_name:
            raise ContextFormatError("root_name не совпадает с заголовком дерева.")
        root_name = found_root_name
    elif embedded_tree:
        raise ContextFormatError("не найден заголовок «## Project tree …:» с деревом.")
    elif not root_name:
        raise ContextFormatError("для части без дерева требуется внешний root_name.")

    # Служебная строка — первая непустая строка файла. В контекстах,
    # созданных раньше, она стояла непосредственно перед деревом.
    meta: dict[str, str] = {}
    first_line = next((_strip_cr(line) for line in lines if _strip_cr(line)), "")
    candidates = [first_line]
    if found_root_name:
        candidates += [
            _strip_cr(line) for line in reversed(lines[:index]) if _strip_cr(line)
        ][:1]
    for candidate in candidates:
        parsed_meta = _parse_meta_line(candidate)
        if parsed_meta is not None:
            meta = parsed_meta
            break

    mode = meta.get("mode", "")
    if mode not in ("", "full", "diff"):
        raise ContextFormatError(f"неизвестный режим контекста: {mode}.")
    is_diff = mode == "diff"
    if is_diff and (not meta.get("id") or not meta.get("base")):
        raise ContextFormatError("diff требует непустые id и base в служебной строке.")

    # 2. Дерево до закрывающей ограды либо начало части без дерева.
    if found_root_name:
        index += 3
        tree_start = index
        while index < count and _strip_cr(lines[index]) != TREE_FENCE_CLOSE:
            index += 1
        if index >= count:
            raise ContextFormatError("дерево проекта не закрыто оградой ```.")
        tree_files = _parse_tree([_strip_cr(line) for line in lines[tree_start:index]])
        index += 1
    else:
        tree_files = frozenset()
        index = external_files_index
        if is_diff:
            deleted_indexes = [
                candidate
                for candidate in range(external_files_index)
                if _strip_cr(lines[candidate]) == DELETED_HEADER
            ]
            if meta.get("part") == "1":
                if not deleted_indexes:
                    raise ContextFormatError(f"ожидался заголовок «{DELETED_HEADER}».")
                index = deleted_indexes[-1]
            elif deleted_indexes:
                raise ContextFormatError("раздел удалений допустим только в первой diff-части.")

    # 3. Явные удаления diff и заголовок раздела с файлами.
    while index < count and not _strip_cr(lines[index]):
        index += 1
    deleted_files: set[str] = set()
    has_deleted_section = is_diff and (embedded_tree or meta.get("part") == "1")
    if has_deleted_section:
        if index >= count or _strip_cr(lines[index]) != DELETED_HEADER:
            raise ContextFormatError(f"строка {index + 1}: ожидался заголовок «{DELETED_HEADER}».")
        index += 1
        while index < count and not _strip_cr(lines[index]):
            index += 1
        if index >= count or _strip_cr(lines[index]) != TREE_FENCE_OPEN:
            raise ContextFormatError(f"строка {index + 1}: ожидалась ограда удалений ```text.")
        index += 1
        while index < count and _strip_cr(lines[index]) != TREE_FENCE_CLOSE:
            rel_path = _strip_cr(lines[index])
            if not rel_path:
                raise ContextFormatError(f"строка {index + 1}: пустая строка в списке удалений.")
            if rel_path.startswith("/"):
                raise ContextFormatError(f"строка {index + 1}: путь удаления должен быть относительным.")
            if rel_path in deleted_files:
                raise ContextFormatError(f"строка {index + 1}: повторное удаление {rel_path}.")
            deleted_files.add(rel_path)
            index += 1
        if index >= count:
            raise ContextFormatError("список удалённых файлов не закрыт оградой ```.")
        index += 1
        while index < count and not _strip_cr(lines[index]):
            index += 1
    elif not is_diff and index < count and _strip_cr(lines[index]) == DELETED_HEADER:
        raise ContextFormatError("раздел удалённых файлов допустим только в diff.")

    if index >= count or _strip_cr(lines[index]) not in FILES_HEADERS:
        raise ContextFormatError(f"строка {index + 1}: ожидался заголовок «{FILES_HEADER}».")
    index += 1

    # 4. Секции файлов.
    header_prefix = f"{FILE_HEADER_PREFIX}{root_name}/"
    files: list[RestoredFile] = []
    file_paths: set[str] = set()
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
        if is_diff and rel_path in file_paths:
            raise ContextFormatError(f"строка {index + 1}: повторная секция файла {rel_path}.")
        file_paths.add(rel_path)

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

    if not files and not is_diff:
        raise ContextFormatError("в контексте нет ни одного файла.")
    if is_diff:
        overlap = file_paths & deleted_files
        if overlap:
            raise ContextFormatError(
                f"файл одновременно изменён и удалён: {sorted(overlap)[0]}."
            )
        if embedded_tree and tree_files != file_paths:
            raise ContextFormatError("дерево diff не совпадает с файловыми секциями.")

    return ParsedContext(
        root_name=root_name,
        files=tuple(files),
        tree_files=tree_files,
        meta=meta,
        deleted_files=frozenset(deleted_files),
    )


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
