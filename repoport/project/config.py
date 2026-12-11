"""
Конфигурация repoport.

Источники настроек (в порядке объединения):

1. **конфиг проекта** — ``<base_dir>/.repoport/config.toml``;
   если в нём нет какого-то ключа, берётся значение из встроенного шаблона
   ``repoport/defaults/config.toml``;
2. **глобальный конфиг пользователя** — ``~/.repoport/config.toml``
   (каталог можно переопределить через ``REPOPORT_CONFIG_DIR``). Он
   дополняет конфиг проекта: название компании, внутренние домены и т.п.
   Если проект — сам домашний каталог, оба пути совпадают, и файл
   читается один раз как конфиг проекта.

Все списки объединяются. Строка с префиксом ``!`` снимает правило,
пришедшее из любого источника. Флаги и скаляры (``[mask].persons``,
``[context]``) не объединяются: действует значение проекта, иначе глобального
конфига, иначе встроенное.

Помимо ``config.toml`` в папке проекта лежат промпт ``prompt.md``,
карта маскирования ``mask_map.json`` и результат генерации.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

from repoport import CONFIG_DIR_NAME, PACKAGE_NAME, PROJECT_NAME, PROJECT_TITLE

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - ветка для Python 3.9 и 3.10
    import tomli as tomllib

CONFIG_FILE_NAME = "config.toml"
PROMPT_FILE_NAME = "prompt.md"
AGENTS_FILE_NAME = "AGENTS.md"
AGENTS_PROMPT_FILE_NAME = "agents_prompt.md"
GITIGNORE_FILE_NAME = ".gitignore"
GITIGNORE_RESOURCE_NAME = "gitignore.txt"
MASK_MAP_FILE_NAME = "mask_map.json"
#: Результат генерации; перезаписывается при каждом запуске. Дата и время
#: генерации записываются в первую строку файла.
DEFAULT_OUTPUT_FILE_NAME = "context.md"

#: Переменная окружения, переопределяющая каталог глобального конфига.
GLOBAL_CONFIG_DIR_ENV = f"{PROJECT_NAME.upper().replace('-', '_')}_CONFIG_DIR"

REMOVE_PREFIX = "!"

#: Разрешённые разделы и ключи config.toml.
_SCHEMA: dict[str, tuple[str, ...]] = {
    "include": ("extensions", "names"),
    "ignore": ("rules",),
    "context": ("split", "max_chars"),
    "mask": (
        "enabled", "terms", "hosts", "persons", "persons_ignore", "urls_ignore", "secrets_ignore"
    ),
}

#: Ключи-флаги (true/false); остальные ключи — списки строк или целые числа.
_BOOL_KEYS: frozenset[tuple[str, str]] = frozenset(
    {("mask", "enabled"), ("mask", "persons"), ("context", "split")}
)
_POSITIVE_INT_KEYS: frozenset[tuple[str, str]] = frozenset({("context", "max_chars")})


class ConfigError(Exception):
    """Конфигурационный файл повреждён или содержит недопустимые значения."""


@dataclass(frozen=True)
class Settings:
    """
    Итоговые настройки после объединения всех источников.

    Attributes:
        include_extensions: расширения белого списка в нижнем регистре (``.py``).
        include_names: имена и wildcard-паттерны имён белого списка.
        ignore_rules: правила исключения.
        mask_terms: пользовательские термины для маскирования.
        mask_hosts: точные hostname и wildcard-шаблоны для маскирования.
        mask_enabled: маскировать ли данные при генерации контекста.
        mask_persons: маскировать ли ФИО на кириллице автоматически.
        mask_persons_ignore: фразы, которые не считаются ФИО.
        mask_urls_ignore: точные URL и шаблоны хостов, которые не маскируются.
        mask_secrets_ignore: значения, которые не считаются секретами.
        context_split: формировать ли комплект из частей вместо одного файла.
        context_max_chars: ориентировочный лимит символов одной части.
    """

    include_extensions: frozenset[str]
    include_names: frozenset[str]
    ignore_rules: frozenset[str]
    mask_terms: tuple[str, ...]
    mask_enabled: bool = True
    mask_persons: bool = True
    mask_persons_ignore: tuple[str, ...] = ()
    mask_urls_ignore: tuple[str, ...] = ()
    mask_secrets_ignore: tuple[str, ...] = ()
    mask_hosts: tuple[str, ...] = ()
    context_split: bool = False
    context_max_chars: int = 100000


# region Пути


def get_config_dir(base_dir: Path) -> Path:
    """
    Возвращает путь к папке ``.repoport/`` проекта.

    Args:
        base_dir: корень проекта.

    Returns:
        Path: base_dir / ".repoport"
    """
    return base_dir / CONFIG_DIR_NAME


def get_project_config_path(base_dir: Path) -> Path:
    """
    Возвращает путь к конфигу проекта.

    Args:
        base_dir: корень проекта.

    Returns:
        Path: путь к .repoport/config.toml
    """
    return get_config_dir(base_dir) / CONFIG_FILE_NAME


def get_mask_map_path(base_dir: Path) -> Path:
    """
    Возвращает путь к файлу карты маскирования.

    Файл содержит исходные (незамаскированные) значения и является локальным
    секретом: он не должен попадать ни в один репозиторий.

    Args:
        base_dir: корень проекта.

    Returns:
        Path: путь к .repoport/mask_map.json
    """
    return get_config_dir(base_dir) / MASK_MAP_FILE_NAME


def get_global_config_dir() -> Path:
    """
    Возвращает каталог глобального конфига пользователя.

    Поведение:
    - переменная окружения ``REPOPORT_CONFIG_DIR`` имеет приоритет;
    - на всех ОС по умолчанию — ``~/.repoport`` в домашнем каталоге
      пользователя (``C:\\Users\\<имя>\\.repoport`` на Windows,
      ``/Users/<имя>/.repoport`` на macOS, ``/home/<имя>/.repoport`` на Linux).

    Returns:
        Path: каталог глобального конфига (может ещё не существовать).
    """
    override = os.environ.get(GLOBAL_CONFIG_DIR_ENV)
    if override:
        return Path(override).expanduser()

    return Path.home() / CONFIG_DIR_NAME


def get_global_config_path() -> Path:
    """
    Возвращает путь к глобальному конфигу пользователя.

    Returns:
        Path: путь к config.toml в каталоге глобального конфига.
    """
    return get_global_config_dir() / CONFIG_FILE_NAME


# endregion


# region Встроенные ресурсы и создание файлов


def read_default_text(filename: str) -> str:
    """
    Читает текстовый ресурс из пакета ``repoport.defaults``.

    Args:
        filename: имя файла ресурса (например, 'prompt.md').

    Returns:
        str: содержимое файла в кодировке utf-8.
    """
    text = (
        resources.files(f"{PACKAGE_NAME}.defaults")
        .joinpath(filename)
        .read_text(encoding="utf-8")
    )
    return (
        text.replace("{{PROJECT_NAME}}", PROJECT_NAME)
        .replace("{{PROJECT_TITLE}}", PROJECT_TITLE)
        .replace("{{CONFIG_DIR_NAME}}", CONFIG_DIR_NAME)
    )


def _write_if_missing(target: Path, content: str) -> bool:
    """
    Создаёт файл с содержимым, если его ещё нет.

    Args:
        target: путь к файлу.
        content: содержимое.

    Returns:
        bool: True, если файл был создан.
    """
    if target.exists():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return True


def init_project(base_dir: Path, mask_enabled: bool = True) -> list[Path]:
    """
    Создаёт ``.repoport/config.toml`` и ``.repoport/prompt.md`` проекта.

    Существующие файлы не перезаписываются.

    Args:
        base_dir: корень проекта.
        mask_enabled: начальное значение ``[mask].enabled`` в конфиге.

    Returns:
        list[Path]: фактически созданные файлы.
    """
    config_dir = get_config_dir(base_dir)
    created: list[Path] = []

    for file_name, resource in (
        (CONFIG_FILE_NAME, "config.toml"),
        (PROMPT_FILE_NAME, "prompt.md"),
    ):
        content = read_default_text(resource)
        if file_name == CONFIG_FILE_NAME and not mask_enabled:
            content = content.replace("enabled = true", "enabled = false", 1)
        target = config_dir / file_name
        if _write_if_missing(target, content):
            created.append(target)

    return created


def init_agents_md(base_dir: Path) -> Path | None:
    """
    Создаёт ``AGENTS.md`` с промптом для coding-агентов, если файла ещё нет.

    Args:
        base_dir: корень восстановленного проекта.

    Returns:
        Path | None: путь к созданному файлу либо None, если файл уже был.
    """
    target = base_dir / AGENTS_FILE_NAME
    if _write_if_missing(target, read_default_text(AGENTS_PROMPT_FILE_NAME)):
        return target
    return None


def init_gitignore(base_dir: Path) -> Path | None:
    """
    Создаёт ``.gitignore`` с типовыми записями, если файла ещё нет.

    Args:
        base_dir: корень восстановленного проекта.

    Returns:
        Path | None: путь к созданному файлу либо None, если файл уже был.
    """
    target = base_dir / GITIGNORE_FILE_NAME
    if _write_if_missing(target, read_default_text(GITIGNORE_RESOURCE_NAME)):
        return target
    return None


def init_global() -> Path | None:
    """
    Создаёт глобальный конфиг пользователя, если его ещё нет.

    Returns:
        Path | None: путь к созданному файлу либо None, если файл уже был.
    """
    target = get_global_config_path()
    if _write_if_missing(target, read_default_text("global_config.toml")):
        return target
    return None


# endregion


# region Чтение и объединение настроек


def _parse_toml(text: str, source: str) -> dict[str, dict[str, Any]]:
    """
    Разбирает и проверяет содержимое config.toml.

    Args:
        text: содержимое файла.
        source: имя источника для сообщений об ошибках.

    Returns:
        dict: разделы и ключи, присутствующие в файле.

    Raises:
        ConfigError: при синтаксической ошибке, неизвестном разделе или ключе,
            либо если значение не является списком строк, boolean-флагом или
            положительным целым, в зависимости от ключа.
    """
    try:
        raw: dict[str, Any] = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{source}: ошибка синтаксиса TOML: {error}") from error

    result: dict[str, dict[str, Any]] = {}
    for section, body in raw.items():
        if section not in _SCHEMA:
            known = ", ".join(f"[{name}]" for name in _SCHEMA)
            raise ConfigError(f"{source}: неизвестный раздел [{section}]. Допустимы: {known}.")
        if not isinstance(body, dict):
            raise ConfigError(f"{source}: [{section}] должен быть разделом.")

        result[section] = {}
        for key, value in body.items():
            if key not in _SCHEMA[section]:
                known = ", ".join(_SCHEMA[section])
                raise ConfigError(
                    f"{source}: неизвестный ключ {section}.{key}. Допустимы: {known}."
                )
            if (section, key) in _BOOL_KEYS:
                if not isinstance(value, bool):
                    raise ConfigError(f"{source}: {section}.{key} должен быть true или false.")
                result[section][key] = value
                continue
            if (section, key) in _POSITIVE_INT_KEYS:
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    raise ConfigError(f"{source}: {section}.{key} должен быть положительным целым.")
                result[section][key] = value
                continue
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ConfigError(f"{source}: {section}.{key} должен быть списком строк.")
            result[section][key] = [item.strip() for item in value if item.strip()]

    return result


def _load_file(path: Path) -> dict[str, dict[str, Any]]:
    """
    Читает config.toml с диска.

    Args:
        path: путь к файлу.

    Returns:
        dict: разобранные настройки; пустой словарь, если файла нет.

    Raises:
        ConfigError: если файл повреждён.
    """
    if not path.exists():
        return {}
    return _parse_toml(path.read_text(encoding="utf-8"), str(path))


def _merge(*layers: list[str]) -> list[str]:
    """
    Объединяет списки правил с учётом снятия через ``!``.

    Порядок первого появления сохраняется, дубликаты отбрасываются.

    Args:
        layers: списки правил из разных источников.

    Returns:
        list[str]: итоговый список без снятых правил.
    """
    additions: list[str] = []
    removals: set[str] = set()

    for layer in layers:
        for item in layer:
            if item.startswith(REMOVE_PREFIX):
                rule = item[len(REMOVE_PREFIX):].strip()
                if rule:
                    removals.add(rule)
            elif item not in additions:
                additions.append(item)

    return [item for item in additions if item not in removals]


def _normalize_extension(extension: str) -> str:
    """
    Приводит расширение к виду ``.py`` (нижний регистр, с точкой).

    Args:
        extension: расширение в любом написании (``py``, ``.PY``).

    Returns:
        str: нормализованное расширение.
    """
    extension = extension.lower()
    return extension if extension.startswith(".") else f".{extension}"


def load_settings(base_dir: Path, use_global: bool = True, restored: bool = False) -> Settings:
    """
    Загружает итоговые настройки проекта.

    Args:
        base_dir: корень проекта.
        use_global: учитывать ли глобальный конфиг пользователя.
        restored: проект восстановлен из контекста; если маскирование не
            включено явно, используется ``[mask].enabled = false``.

    Returns:
        Settings: объединённые настройки.

    Raises:
        ConfigError: если какой-либо из конфигов повреждён.
    """
    builtin = _parse_toml(read_default_text("config.toml"), "встроенный config.toml")
    project_path = get_project_config_path(base_dir)
    global_path = get_global_config_path()
    project = _load_file(project_path)

    same_file = global_path.resolve() == project_path.resolve()
    global_ = _load_file(global_path) if use_global and not same_file else {}

    def values(section: str, key: str) -> list[str]:
        """Объединяет значения ключа: проект (или встроенный шаблон) + глобальный."""
        project_value = project.get(section, {}).get(key)
        base = project_value if project_value is not None else builtin[section][key]
        return _merge(base, global_.get(section, {}).get(key, []))

    def flag(section: str, key: str, default: bool | None = None) -> bool:
        """Флаг: проект, глобальный конфиг, особое или встроенное значение."""
        for layer in (project, global_):
            value = layer.get(section, {}).get(key)
            if value is not None:
                return bool(value)
        if default is not None:
            return default
        return bool(builtin[section][key])

    def positive_int(section: str, key: str) -> int:
        """Положительное целое: проект, глобальный конфиг, встроенное значение."""
        for layer in (project, global_, builtin):
            value = layer.get(section, {}).get(key)
            if value is not None:
                return int(value)
        raise ConfigError(f"отсутствует обязательная настройка {section}.{key}.")

    def extensions() -> list[str]:
        """Объединяет расширения, нормализуя их до слияния (``!INI`` снимает ``.ini``)."""
        def normalize(items: list[str]) -> list[str]:
            return [
                REMOVE_PREFIX + _normalize_extension(item[1:])
                if item.startswith(REMOVE_PREFIX)
                else _normalize_extension(item)
                for item in items
            ]

        project_value = project.get("include", {}).get("extensions")
        base = project_value if project_value is not None else builtin["include"]["extensions"]
        return _merge(normalize(base), normalize(global_.get("include", {}).get("extensions", [])))

    return Settings(
        include_extensions=frozenset(extensions()),
        include_names=frozenset(values("include", "names")),
        ignore_rules=frozenset(values("ignore", "rules")),
        mask_terms=tuple(values("mask", "terms")),
        mask_hosts=tuple(values("mask", "hosts")),
        mask_enabled=flag("mask", "enabled", not restored),
        mask_persons=flag("mask", "persons"),
        mask_persons_ignore=tuple(values("mask", "persons_ignore")),
        mask_urls_ignore=tuple(values("mask", "urls_ignore")),
        mask_secrets_ignore=tuple(values("mask", "secrets_ignore")),
        context_split=flag("context", "split"),
        context_max_chars=positive_int("context", "max_chars"),
    )


# endregion
