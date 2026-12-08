"""
Регулярные выражения для автоматического маскирования.

Каждое правило описывает, что искать и какую часть найденного заменять:

- ``group = 0`` — заменяется всё совпадение целиком (URL, e-mail, JWT, PEM);
- имя группы — заменяется только значение, а ключ или заголовок
  остаётся видимым (``password = __MASK_SECRET_01__``);
- кортеж имён групп — заменяется первая сработавшая из них (значение может
  быть в двойных кавычках, одинарных или без кавычек).

У правила может быть фильтр ``accept``: он отсекает совпадения, которые
похожи на секрет только формально — аннотации типов (``password: str``),
обращения к переменным окружения (``os.environ["TOKEN"]``), шаблоны
(``${DB_PASSWORD}``) и т.п.

Порядок правил в ``RULES`` значим: более специфичные правила идут раньше
общих, чтобы токен не был замаскирован как «просто значение ключа».
"""

from __future__ import annotations

import re
from keyword import iskeyword
from collections.abc import Callable
from dataclasses import dataclass

from repoport.masking.mask_map import (
    KIND_EMAIL,
    KIND_JWT,
    KIND_PEM,
    KIND_SECRET,
    KIND_TOKEN,
    KIND_URL,
)

#: Фильтр совпадения: получает совпадение и найденное значение,
#: возвращает True, если значение действительно нужно маскировать.
AcceptFn = Callable[[re.Match[str], str], bool]


@dataclass(frozen=True)
class Rule:
    """
    Правило автоматического маскирования.

    Attributes:
        kind: тип значения, попадающий в плейсхолдер.
        pattern: скомпилированное регулярное выражение.
        group: номер, имя или кортеж имён групп, подлежащих замене
            (0 — всё совпадение целиком; из кортежа берётся первая
            непустая группа).
        accept: необязательный фильтр ложных срабатываний.
    """

    kind: str
    pattern: re.Pattern[str]
    group: int | str | tuple[str, ...] = 0
    accept: AcceptFn | None = None


# region Фильтры ложных срабатываний

#: Значения, которые в коде означают тип или литерал, а не секрет.
_NON_SECRET_WORDS: frozenset[str] = frozenset(
    {
        "str", "bytes", "int", "float", "bool", "dict", "list", "tuple",
        "object", "any", "optional", "union", "secretstr", "secretbytes",
        "path", "none", "null", "nil", "true", "false", "...",
    }
)

#: Заглушки из документации — не маскируются даже в кавычках.
_ELLIPSIS_VALUES: frozenset[str] = frozenset({"...", "…"})

#: Начала значений-ссылок: шаблоны, подстановки окружения, плейсхолдеры.
_TEMPLATE_PREFIXES: tuple[str, ...] = ("{", "$", "%(", "<")

_IDENTIFIER_CHAIN_RE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")

#: Вызов функции целиком: get_password(), role_secrets.get("x"),
_CALL_RE = re.compile(r"[A-Za-z_][\w.]*\(.*\),?")


def _is_reference(value: str) -> bool:
    """
    Проверяет, что значение — ссылка на секрет, а не сам секрет.

    Args:
        value: найденное значение.

    Returns:
        bool: True для шаблонов вида ``{token}``, ``${PASSWORD}``, ``%(pwd)s``,
            ``<your-password>``.
    """
    return value.startswith(_TEMPLATE_PREFIXES)


def _is_dotted_identifier(value: str) -> bool:
    """
    Проверяет, что значение — цепочка идентификаторов минимум с одной точкой.

    Args:
        value: найденное значение.

    Returns:
        bool: True для цепочек вида ``config.X`` и ``a.b.c``.
    """
    return "." in value and _IDENTIFIER_CHAIN_RE.fullmatch(value) is not None


def _accept_secret_value_impl(
    match: re.Match[str], value: str, skip_dotted: bool
) -> bool:
    """
    Решает, является ли значение пары «ключ — значение» секретом.

    Args:
        match: совпадение правила (должно содержать группы ``kw`` и ``bare``).
        value: найденное значение.
        skip_dotted: пропускать ли точечные цепочки идентификаторов без кавычек.

    Returns:
        bool: True, если значение нужно маскировать.
    """
    if _is_reference(value):
        return False
    if "{" in value or "}" in value:
        return False

    keyword = match.group("kw").casefold()
    if value.casefold() == keyword or value in _ELLIPSIS_VALUES:
        return False

    if match.group("bare") is None:
        return True

    if skip_dotted and _is_dotted_identifier(value):
        return False

    if value.casefold() in _NON_SECRET_WORDS or iskeyword(value):
        return False

    if _CALL_RE.fullmatch(value):
        return False

    tail = match.string[match.end("bare"):match.end("bare") + 1]
    if tail in ("(", "["):
        return False

    if _IDENTIFIER_CHAIN_RE.fullmatch(value):
        keyword_forms = (keyword, keyword + "_key", keyword + "-key")
        last = value.rsplit(".", 1)[-1].casefold()
        if last in keyword_forms or any(
            last.endswith(("_" + form, "-" + form)) for form in keyword_forms
        ):
            return False

    return True


def accept_secret_value(match: re.Match[str], value: str) -> bool:
    """
    Решает, является ли значение в коде парой «ключ — значение» с секретом.

    Не маскируются:
    - шаблоны, подстановки и значения с фигурными скобками;
    - значение, равное самому ключевому слову (``KIND_TOKEN = "TOKEN"``),
      и многоточие (``{"password": "..."}``);
    - для значений без кавычек:
      - точечные цепочки идентификаторов (``config.SECRET_KEY``);
      - ключевые слова Python (``"sasl": if …``, ``password: raise``);
      - имена типов и литералы (``password: str``, ``token = None``);
      - вызов функции целиком (``sasl_password=role_secrets.get("x"),``);
      - вызовы и обращения по индексу (``get_password()``, ``os.environ[...]``);
      - переменная, названная так же, как ключ
        (``{"password": password}``, ``token=self.token``,
        ``SECRET_KEY = secret_key``).

    Args:
        match: совпадение правила (должно содержать группы ``kw`` и ``bare``).
        value: найденное значение.

    Returns:
        bool: True, если значение нужно маскировать.
    """
    return _accept_secret_value_impl(match, value, skip_dotted=True)


def accept_env_secret_value(match: re.Match[str], value: str) -> bool:
    """
    Решает, является ли значение строки .env секретом.

    Точечные значения маскируются, остальные проверки общие с кодом.

    Args:
        match: совпадение правила (должно содержать группы ``kw`` и ``bare``).
        value: найденное значение.

    Returns:
        bool: True, если значение нужно маскировать.
    """
    return _accept_secret_value_impl(match, value, skip_dotted=False)


def accept_url(match: re.Match[str], value: str) -> bool:
    """
    Фильтр для URL: пропускает шаблоны в хосте или порте
    (``f"https://{host}/api"``, ``http://127.0.0.1:{args.port}``).

    Args:
        match: совпадение правила.
        value: найденный URL.

    Returns:
        bool: True, если URL нужно маскировать.
    """
    rest = value.partition("://")[2]
    authority = rest
    for delimiter in "/?#":
        authority = authority.split(delimiter, 1)[0]
    if "{" in authority or "}" in authority:
        return False
    return not _is_reference(rest)


def accept_header_value(match: re.Match[str], value: str) -> bool:
    """
    Фильтр значений заголовков: пропускает шаблоны и ссылки ``self.*``/``cls.*``.

    Args:
        match: совпадение правила.
        value: найденное значение.

    Returns:
        bool: True, если значение нужно маскировать.
    """
    if _is_reference(value):
        return False
    if "{" in value or "}" in value:
        return False
    if value.startswith(("self.", "cls.")) and _IDENTIFIER_CHAIN_RE.fullmatch(value):
        return False
    return True


# endregion


# region Регулярные выражения

# PEM-блоки приватных ключей (многострочные)
PEM_PRIVATE_KEY_RE = re.compile(
    r"(?s)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)

# Заголовок Authorization в любом месте строки: HTTP-файлы, curl, словари.
AUTH_HEADER_RE = re.compile(
    r"(?i)\bAuthorization['\"]?\s*[:=]\s*[fF]?['\"]?"
    r"(?:Bearer|Basic|Token|OAuth)\s+(?P<val>[^\s'\",;)}\]]+)"
)

# Заголовки с токенами GitLab и Vault
TOKEN_HEADER_RE = re.compile(
    r"(?i)\b(?:PRIVATE-TOKEN|JOB-TOKEN|X-Vault-Token)['\"]?\s*:\s*['\"]?"
    r"(?P<val>[^\s'\",;)}\]]+)"
)

# JWT: три base64url-сегмента. Квантификаторы жадные, чтобы подпись
# не обрывалась на символе «-».
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+")

# Токены сервисов, встречающиеся «просто строкой»
GITLAB_TOKEN_RE = re.compile(
    r"\bgl(?:pat|rt|oat|cbt|dt|ptt|ft|soat|imt|agent)-[A-Za-z0-9_\-]{16,}(?![A-Za-z0-9_\-])"
)
# Vault: старый формат s.<24 символа>, новый hvs./hvb./hvr.<…>.
# Ограничение длины для «s.» отсекает обращения вида s.someLongMethodName().
VAULT_TOKEN_RE = re.compile(
    r"\b(?:s\.[A-Za-z0-9]{24}|hv[sbr]\.[A-Za-z0-9_\-]{24,})(?![\w(\-])"
)
GITHUB_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{30,}\b")
AWS_ACCESS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
SLACK_TOKEN_RE = re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}")
LLM_API_KEY_RE = re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{20,}")

# URL целиком, включая host, path и query. Не захватывает обратные кавычки,
# обратный слэш (литерал \n в строке) и завершающую пунктуацию.
# Фигурные скобки допустимы: https://host/{id} маскируется целиком.
URL_RE = re.compile(
    r"\b[a-zA-Z][a-zA-Z0-9+.\-]*://"
    r"[^\s<>\"'`\\)\]]*[^\s<>\"'`\\)\].,;:!?]",
    re.UNICODE,
)

# E-mail адреса
EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b", re.UNICODE)

# Ключевые слова, по которым ключ считается секретным.
_SECRET_KEYWORDS = (
    r"password|passwd|pwd|secret|token|bearer|requirepass|jaas|"
    r"api[_-]?key|access[_-]?key|client[_-]?secret|private[_-]?key|"
    r"sasl(?:\.[a-z0-9_\-]+)*"
)

# Ключ: ключевое слово как последний компонент идентификатора с любым
# префиксом (DB_PASSWORD, KAFKA_SASL_PASSWORD, x-vault-token) и
# необязательным суффиксом _key (SECRET_KEY). Компоненты разделяются «_»,
# «-» или «.», поэтому token_count и max_tokens ключами не считаются.
_SECRET_KEY = (
    r"(?<![A-Za-z0-9])(?:[A-Za-z0-9]+[_.\-])*"
    rf"(?P<kw>{_SECRET_KEYWORDS})"
    r"(?:[_.\-]key)?(?![A-Za-z0-9])"
    r"['\"]?"  # закрывающая кавычка ключа: {"password": ...}
)

# Значение: в двойных кавычках, в одинарных (с префиксом строки f/r/b/u)
# или без кавычек. Без кавычек значение не может начинаться с «=»
# (сравнение password == ...) и обрывается на скобках, разделителях,
# обратной кавычке (inline-код в docstring и markdown) и обратном слэше
# (литерал \n внутри строки Python).
_SECRET_VALUE = (
    r"(?:[rRbBuUfF]{0,2}\"(?P<dq>[^\"\r\n]*)\""
    r"|[rRbBuUfF]{0,2}'(?P<sq>[^'\r\n]*)'"
    r"|(?P<bare>[^\s'\"`\\=,;)\]}(\[][^\s'\"`\\,;)\]}(\[]*))"
)

# Разделители «=» и «:» окружаются только пробелами и табуляцией, но не
# переводом строки: иначе в «if x == "sasl":» значением стало бы первое
# слово следующей строки.

# redis.conf: ключ и значение разделены пробелом (значение не «=» и не «:»)
REDIS_AUTH_RE = re.compile(
    r"(?im)^[ \t]*(?:requirepass|masterauth)[ \t]+(?P<val>[^\s=:]\S*)"
)

# Строка .env: KEY=VALUE без отступа, значение — до конца строки (без \r).
# Отступ не допускается: строка «    password=get()» — это аргумент функции
# в коде, а не строка .env.
ENV_SECRET_RE = re.compile(
    rf"(?im)^(?:export[ \t]+)?{_SECRET_KEY}="
    r"(?:\"(?P<dq>[^\"\r\n]*)\"|'(?P<sq>[^'\r\n]*)'|(?P<bare>[^\s'\"#][^\r\n]*?))[ \t]*\r?$"
)

# Присваивание в коде и конфигах: key = value, key: Type = value.
SECRET_ASSIGN_RE = re.compile(
    rf"(?i){_SECRET_KEY}"
    r"(?:[ \t]*:[ \t]*[A-Za-z_][\w.\[\], |]*?)?"  # необязательная аннотация типа
    r"[ \t]*=[ \t]*"
    + _SECRET_VALUE
)

# Пара через двоеточие: YAML, JSON, словари Python.
SECRET_COLON_RE = re.compile(rf"(?i){_SECRET_KEY}[ \t]*:[ \t]*" + _SECRET_VALUE)

_VALUE_GROUPS: tuple[str, ...] = ("dq", "sq", "bare")


#: Правила в порядке применения.
RULES: tuple[Rule, ...] = (
    Rule(kind=KIND_PEM, pattern=PEM_PRIVATE_KEY_RE),
    Rule(kind=KIND_SECRET, pattern=AUTH_HEADER_RE, group="val", accept=accept_header_value),
    Rule(kind=KIND_TOKEN, pattern=TOKEN_HEADER_RE, group="val", accept=accept_header_value),
    Rule(kind=KIND_JWT, pattern=JWT_RE),
    Rule(kind=KIND_TOKEN, pattern=GITLAB_TOKEN_RE),
    Rule(kind=KIND_TOKEN, pattern=VAULT_TOKEN_RE),
    Rule(kind=KIND_TOKEN, pattern=GITHUB_TOKEN_RE),
    Rule(kind=KIND_TOKEN, pattern=AWS_ACCESS_KEY_RE),
    Rule(kind=KIND_TOKEN, pattern=SLACK_TOKEN_RE),
    Rule(kind=KIND_TOKEN, pattern=LLM_API_KEY_RE),
    Rule(kind=KIND_URL, pattern=URL_RE, accept=accept_url),
    Rule(kind=KIND_EMAIL, pattern=EMAIL_RE),
    Rule(kind=KIND_SECRET, pattern=REDIS_AUTH_RE, group="val", accept=accept_header_value),
    Rule(kind=KIND_SECRET, pattern=ENV_SECRET_RE, group=_VALUE_GROUPS, accept=accept_env_secret_value),
    Rule(kind=KIND_SECRET, pattern=SECRET_ASSIGN_RE, group=_VALUE_GROUPS, accept=accept_secret_value),
    Rule(kind=KIND_SECRET, pattern=SECRET_COLON_RE, group=_VALUE_GROUPS, accept=accept_secret_value),
)


# endregion
