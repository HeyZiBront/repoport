"""
Рендер снимка проекта в markdown-контекст для передачи в LLM.

Формат вывода:

1. служебная строка ``<!-- repoport: date=… time=… id=… base=… -->`` —
   дата и время генерации, идентификатор выгрузки и, для восстановленного
   проекта, выгрузки-основы
2. текст промпта из ``.repoport/prompt.md`` (если файл есть)
3. дерево проекта
4. содержимое файлов

Для восстановленного проекта ``render_diff_markdown`` добавляет между деревом
и содержимым раздел явных удалений; дерево и файловые секции содержат только
операции diff. Модуль ``context.parts`` использует эти же чистые renderer и
``render_file_section`` для частей комплекта с внешним общим деревом.

Пути в заголовках относительные и записываются через ``/`` независимо от
операционной системы. Абсолютный путь до проекта не выводится: он ничего не
даёт модели, но раскрывает структуру рабочей машины.

Формат читается и моделью, и командой ``repoport restore``, которая
восстанавливает из него файлы побайтово точно. Секция файла:

    ### <проект>/<путь>
    <пустая строка>
    ```<язык>[ no-eol]
    <содержимое файла как есть>
    ```

- содержимое не обрезается: табуляция, пустые строки в конце и ``\r\n``
  сохраняются;
- если файл не заканчивается переводом строки, перед закрывающей оградой
  добавляется ``\n``, а в строку открывающей ограды — пометка ``no-eol``;
- ограда длиннее любой последовательности обратных кавычек в файле, поэтому
  строка, равная ограде, внутри содержимого встретиться не может.

Изменения формата должны сопровождаться изменениями в ``context.parser``.
"""

from __future__ import annotations

from repoport import PROJECT_NAME, __version__
from repoport.project.collector import CollectedFile, ProjectSnapshot, TreeNode

TREE_HEADER_PREFIX = "## Project tree "
FILES_HEADER = "## File contents:"
DELETED_HEADER = "## Deleted files:"
FILE_HEADER_PREFIX = "### "
TREE_FENCE_OPEN = "```text"
TREE_FENCE_CLOSE = "```"

META_PREFIX = f"<!-- {PROJECT_NAME}: "
META_SUFFIX = " -->"

#: Пометка в строке открывающей ограды: файл не заканчивается переводом строки.
NO_EOL_MARKER = "no-eol"

#: Соответствие расширения файла языку markdown-блока.
LANGUAGE_BY_SUFFIX: dict[str, str] = {
    ".py": "python",
    ".md": "md",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".sql": "sql",
    ".sh": "bash",
    ".txt": "text",
    ".cfg": "ini",
    ".html": "html",
    ".css": "css",
    ".js": "javascript",
    ".ts": "typescript",
}


def detect_language(rel_path: str) -> str:
    """
    Определяет язык markdown-блока по расширению файла.

    Args:
        rel_path: относительный путь к файлу.

    Returns:
        str: имя языка либо 'text', если расширение неизвестно.
    """
    _, _, suffix = rel_path.rpartition(".")
    if not suffix or suffix == rel_path:
        return "text"
    return LANGUAGE_BY_SUFFIX.get(f".{suffix.lower()}", "text")


def make_fence(text: str) -> str:
    """
    Подбирает безопасную длину ограды markdown-блока.

    Ограда должна быть длиннее самой длинной последовательности символов ``` `
    в тексте, иначе блок закроется раньше времени.

    Args:
        text: содержимое файла.

    Returns:
        str: строка из символов ``` ` ``` длиной не менее трёх.
    """
    max_backticks = 0
    current = 0

    for char in text:
        if char == "`":
            current += 1
            max_backticks = max(max_backticks, current)
        else:
            current = 0

    return "`" * max(3, max_backticks + 1)


def render_tree(nodes: tuple[TreeNode, ...], prefix: str = "") -> list[str]:
    """
    Рисует дерево проекта в псевдографике.

    Args:
        nodes: узлы текущего уровня.
        prefix: префикс отступа, накапливаемый при рекурсии.

    Returns:
        list[str]: строки дерева.
    """
    lines: list[str] = []

    for index, node in enumerate(nodes):
        is_last = index == len(nodes) - 1
        connector = "└── " if is_last else "├── "
        lines.append(f"{prefix}{connector}{node.name}")

        if node.is_dir:
            lines.extend(
                render_tree(node.children, prefix + ("    " if is_last else "│   "))
            )

    return lines


def render_file_section(root_name: str, file: CollectedFile) -> str:
    """
    Формирует секцию с содержимым одного файла.

    Содержимое выводится как есть, без обрезки. Формат описан в docstring
    модуля и должен совпадать с разбором в ``context.parser``.

    Args:
        root_name: имя корневого каталога проекта.
        file: собранный файл.

    Returns:
        str: текст секции, заканчивающийся переводом строки.
    """
    text = file.text
    fence = make_fence(text)

    info = detect_language(file.rel_path)
    body = text
    if text and not text.endswith("\n"):
        info = f"{info} {NO_EOL_MARKER}"
        body = f"{text}\n"

    return f"{FILE_HEADER_PREFIX}{root_name}/{file.rel_path}\n\n{fence}{info}\n{body}{fence}\n"


def _meta_with_library_version(meta: dict[str, str]) -> dict[str, str]:
    """Добавляет версию библиотеки и упорядочивает поля мета-строки."""
    ordered_keys = ("date", "time", "version", "id", "base", "mode", "split", "part")
    values = {**meta, "version": __version__}
    result = {key: values[key] for key in ordered_keys if values.get(key)}
    result.update((key, value) for key, value in values.items() if key not in result)
    return result


def render_meta(meta: dict[str, str]) -> str:
    """
    Формирует служебную строку контекста.

    Args:
        meta: пары ключ — значение (``date``, ``time``, ``version``, ``id``,
            ``base``). Значения не должны содержать пробелов.

    Returns:
        str: строка вида
            ``<!-- repoport: date=26.10.2026 time=09:00 id=a1b2c3 -->``.
    """
    pairs = " ".join(f"{key}={value}" for key, value in meta.items() if value)
    return f"{META_PREFIX}{pairs}{META_SUFFIX}"


def render_markdown(
    snapshot: ProjectSnapshot,
    prompt_header: str = "",
    meta: dict[str, str] | None = None,
    include_tree: bool = True,
) -> str:
    """
    Собирает итоговый markdown-контекст проекта.

    Args:
        snapshot: снимок проекта (уже замаскированный, если это требуется).
        prompt_header: текст промпта, добавляемый после служебной строки.
        meta: служебные данные выгрузки (``date``, ``time``, ``id``, ``base``);
            записываются первой строкой файла с версией библиотеки.
        include_tree: включать ли дерево; части формата 2 используют внешнее.

    Returns:
        str: полный текст контекста.
    """
    meta_header = f"{render_meta(_meta_with_library_version(meta))}\n\n" if meta else ""
    lines: list[str] = []
    if include_tree:
        lines.extend(
            [
                f"{TREE_HEADER_PREFIX}{snapshot.root_name}:",
                "",
                TREE_FENCE_OPEN,
                *render_tree(snapshot.tree),
                TREE_FENCE_CLOSE,
                "",
            ]
        )
    lines.extend([FILES_HEADER, ""])
    sections = [render_file_section(snapshot.root_name, file) for file in snapshot.files]

    return meta_header + prompt_header + "\n".join(lines) + "\n" + "\n".join(sections)


def render_diff_markdown(
    snapshot: ProjectSnapshot,
    deleted_files: frozenset[str],
    prompt_header: str = "",
    meta: dict[str, str] | None = None,
    include_tree: bool = True,
    include_deleted: bool = True,
) -> str:
    """Формирует одиночный накопительный diff или часть без дерева."""
    meta_header = f"{render_meta(_meta_with_library_version(meta))}\n\n" if meta else ""
    lines: list[str] = []
    if include_tree:
        lines.extend(
            [
                f"{TREE_HEADER_PREFIX}{snapshot.root_name}:",
                "",
                TREE_FENCE_OPEN,
                *render_tree(snapshot.tree),
                TREE_FENCE_CLOSE,
                "",
            ]
        )
    if include_deleted:
        lines.extend(
            [
                DELETED_HEADER,
                "",
                TREE_FENCE_OPEN,
                *sorted(deleted_files),
                TREE_FENCE_CLOSE,
                "",
            ]
        )
    lines.extend([FILES_HEADER, ""])
    sections = [render_file_section(snapshot.root_name, file) for file in snapshot.files]

    return meta_header + prompt_header + "\n".join(lines) + "\n" + "\n".join(sections)
