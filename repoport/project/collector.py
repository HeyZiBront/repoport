"""
Сбор снимка проекта: дерево каталогов и содержимое файлов.

Модуль намеренно не знает ни о маскировании, ни о формате вывода — он только
читает файловую систему и возвращает структуру данных. Это позволяет одному
и тому же снимку иметь несколько представлений (markdown-контекст сейчас,
файловое зеркало в будущих версиях).

Кодировка: файлы читаются строго в utf-8. Если файл не декодируется,
сбор прерывается исключением ``UndecodableFileError`` — молча портить данные
недопустимо, поскольку контекст может применяться обратно к проекту.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from repoport.project.ignores import FileFilter


class UndecodableFileError(Exception):
    """
    Файл не удалось прочитать как utf-8.

    Attributes:
        path: путь к проблемному файлу.
        rel_path: относительный путь от корня проекта.
        reason: текстовое описание ошибки декодирования.
    """

    def __init__(self, path: Path, rel_path: str, reason: str) -> None:
        self.path = path
        self.rel_path = rel_path
        self.reason = reason
        super().__init__(f"Файл {rel_path} не читается как utf-8: {reason}")


@dataclass(frozen=True)
class CollectedFile:
    """
    Файл проекта, попавший в снимок.

    Attributes:
        rel_path: относительный путь от корня проекта в POSIX-виде.
        text: содержимое файла как есть, без обрезки пробелов.
    """

    rel_path: str
    text: str


@dataclass(frozen=True)
class TreeNode:
    """
    Узел дерева проекта.

    Attributes:
        name: имя файла или каталога.
        is_dir: True для каталога.
        children: дочерние узлы (для файлов — пустой кортеж).
    """

    name: str
    is_dir: bool
    children: tuple[TreeNode, ...] = field(default=())


@dataclass(frozen=True)
class ProjectSnapshot:
    """
    Снимок проекта.

    Attributes:
        root_name: имя корневого каталога проекта.
        tree: корневые узлы дерева.
        files: собранные файлы в порядке обхода.
    """

    root_name: str
    tree: tuple[TreeNode, ...]
    files: tuple[CollectedFile, ...]


def _read_text_strict(path: Path, rel_path: str) -> str:
    """
    Читает файл строго в utf-8.

    Args:
        path: путь к файлу.
        rel_path: относительный путь (для сообщения об ошибке).

    Returns:
        str: содержимое файла.

    Raises:
        UndecodableFileError: если файл не декодируется как utf-8.
    """
    data = path.read_bytes()
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise UndecodableFileError(path, rel_path, str(error)) from error


def collect_project(base_dir: Path, file_filter: FileFilter) -> ProjectSnapshot:
    """
    Обходит проект и собирает дерево вместе с содержимым файлов.

    В дерево и в содержимое попадают только файлы из белого списка.
    Каталоги, в которых не осталось ни одного такого файла, в дерево
    не выводятся.

    Args:
        base_dir: корень проекта.
        file_filter: фильтр файлов (исключения и белый список).

    Returns:
        ProjectSnapshot: снимок проекта.

    Raises:
        UndecodableFileError: если какой-либо файл не читается как utf-8.
    """
    files: list[CollectedFile] = []

    def walk(cur_dir: Path) -> tuple[TreeNode, ...]:
        """
        Рекурсивно обходит каталог и строит его поддерево.

        Args:
            cur_dir: текущий каталог.

        Returns:
            tuple[TreeNode, ...]: узлы текущего уровня.
        """
        entries = sorted(
            (
                entry
                for entry in cur_dir.iterdir()
                if not file_filter.is_ignored(entry)
            ),
            key=lambda entry: (entry.is_file(), entry.name),
        )

        nodes: list[TreeNode] = []
        for entry in entries:
            if entry.is_dir():
                children = walk(entry)
                if children:
                    nodes.append(TreeNode(name=entry.name, is_dir=True, children=children))
                continue

            if not entry.is_file() or not file_filter.is_included(entry):
                continue

            rel_path = entry.relative_to(base_dir).as_posix()
            files.append(
                CollectedFile(
                    rel_path=rel_path, text=_read_text_strict(entry, rel_path)
                )
            )
            nodes.append(TreeNode(name=entry.name, is_dir=False))

        return tuple(nodes)

    tree = walk(base_dir)

    return ProjectSnapshot(root_name=base_dir.name, tree=tree, files=tuple(files))


def select_snapshot_files(
    snapshot: ProjectSnapshot,
    selected_paths: frozenset[str],
) -> ProjectSnapshot:
    """Возвращает выбранные файлы и дерево только этих файлов."""

    def select_nodes(
        nodes: tuple[TreeNode, ...], parent_path: str
    ) -> tuple[TreeNode, ...]:
        """Сохраняет выбранные файлы и необходимые родительские каталоги."""
        selected: list[TreeNode] = []
        for node in nodes:
            rel_path = f"{parent_path}/{node.name}" if parent_path else node.name
            if node.is_dir:
                children = select_nodes(node.children, rel_path)
                if children:
                    selected.append(
                        TreeNode(name=node.name, is_dir=True, children=children)
                    )
            elif rel_path in selected_paths:
                selected.append(node)
        return tuple(selected)

    return ProjectSnapshot(
        root_name=snapshot.root_name,
        tree=select_nodes(snapshot.tree, ""),
        files=tuple(file for file in snapshot.files if file.rel_path in selected_paths),
    )
