"""
Фильтр файлов: какие файлы и каталоги попадают в контекст.

Правила берутся из итоговых настроек (``config.Settings``):

- ``[ignore].rules`` — исключения для файлов и каталогов;
- ``[include]`` — белый список: файл попадает в контекст, только если его
  расширение есть в ``extensions`` или имя подходит под ``names``.

Каталоги белым списком не фильтруются — только исключениями.
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from pathlib import Path

from repoport.project.config import Settings

_WILDCARD_CHARS = ("*", "?", "[")


def _has_wildcard(rule: str) -> bool:
    """
    Проверяет, является ли правило wildcard-паттерном.

    Args:
        rule: правило.

    Returns:
        bool: True, если в правиле есть ``*``, ``?`` или ``[``.
    """
    return any(char in rule for char in _WILDCARD_CHARS)


@dataclass(frozen=True)
class FileFilter:
    """
    Фильтр файлов проекта.

    Attributes:
        base_dir: корень проекта.
        name_rules: точные правила по имени (``.git``, ``poetry.lock``).
        path_rules: точные правила по относительному пути (``app/legacy``).
        pattern_rules: wildcard-паттерны (``*.egg-info``, ``docs/*.md``).
        include_extensions: расширения белого списка.
        include_names: имена и паттерны имён белого списка.
        forced_files: файлы, которые включаются всегда, в обход белого
            списка и исключений. Это файлы, восстановленные из контекста
            (``restore.json``): если такой файл есть на диске, он обязан
            попасть в следующий контекст, иначе машина А примет его
            отсутствие за удаление.
        forced_dirs: каталоги на пути к ``forced_files``.
    """

    base_dir: Path
    name_rules: frozenset[str]
    path_rules: frozenset[str]
    pattern_rules: frozenset[str]
    include_extensions: frozenset[str]
    include_names: frozenset[str]
    forced_files: frozenset[str] = frozenset()
    forced_dirs: frozenset[str] = frozenset()

    @classmethod
    def from_settings(
        cls,
        base_dir: Path,
        settings: Settings,
        forced_files: frozenset[str] = frozenset(),
    ) -> "FileFilter":
        """
        Создаёт фильтр из итоговых настроек.

        Args:
            base_dir: корень проекта.
            settings: объединённые настройки.
            forced_files: файлы, включаемые всегда (восстановленные из контекста).

        Returns:
            FileFilter: готовый фильтр.
        """
        name_rules: set[str] = set()
        path_rules: set[str] = set()
        pattern_rules: set[str] = set()

        for raw_rule in settings.ignore_rules:
            rule = raw_rule.replace("\\", "/").strip("/")
            if not rule:
                continue
            if _has_wildcard(rule):
                pattern_rules.add(rule)
            elif "/" in rule:
                path_rules.add(rule)
            else:
                name_rules.add(rule)

        return cls(
            base_dir=base_dir,
            name_rules=frozenset(name_rules),
            path_rules=frozenset(path_rules),
            pattern_rules=frozenset(pattern_rules),
            include_extensions=settings.include_extensions,
            include_names=settings.include_names,
            forced_files=forced_files,
            forced_dirs=frozenset(
                "/".join(parts[:depth])
                for parts in (path.split("/") for path in forced_files)
                for depth in range(1, len(parts))
            ),
        )

    def is_ignored(self, path: Path) -> bool:
        """
        Проверяет, исключён ли файл или каталог правилами ``[ignore]``.

        Правило срабатывает, если:
        - имя или любой каталог на пути совпадает с правилом по имени;
        - относительный путь совпадает с правилом-путём или лежит внутри него;
        - имя или относительный путь подходит под wildcard-паттерн.

        Args:
            path: проверяемый путь внутри base_dir.

        Returns:
            bool: True, если путь исключён.
        """
        rel_path = path.relative_to(self.base_dir)
        rel_posix = rel_path.as_posix()

        if rel_posix in self.forced_files or rel_posix in self.forced_dirs:
            return False

        if any(part in self.name_rules for part in rel_path.parts):
            return True

        for rule in self.path_rules:
            if rel_posix == rule or rel_posix.startswith(rule + "/"):
                return True

        for pattern in self.pattern_rules:
            if fnmatch.fnmatch(path.name, pattern) or fnmatch.fnmatch(rel_posix, pattern):
                return True

        return False

    def is_included(self, path: Path) -> bool:
        """
        Проверяет, проходит ли файл белый список ``[include]``.

        Args:
            path: путь к файлу.

        Returns:
            bool: True, если расширение или имя файла есть в белом списке.
        """
        if self.forced_files and path.relative_to(self.base_dir).as_posix() in self.forced_files:
            return True
        if path.suffix.lower() in self.include_extensions:
            return True
        return any(fnmatch.fnmatch(path.name, pattern) for pattern in self.include_names)
