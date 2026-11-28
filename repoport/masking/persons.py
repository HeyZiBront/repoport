"""
Распознавание русских ФИО в тексте.

Детектор работает без внешних зависимостей. Он ищет цепочки слов на
кириллице, разделённых только пробелами (без перевода строки), и находит в
них ФИО по устойчивым признакам:

- **имя** — по словарю (``person_data``) со всеми падежными формами;
- **отчество** — по суффиксам ``-ович/-евич``, ``-овна/-евна``,
  ``-ич/-ична`` (Ильич, Кузьминична) и тюркским частицам ``оглы``/``кызы``;
- **фамилия** — по суффиксам (``-ов``, ``-ин``, ``-ский``, ``-енко``,
  ``-дзе``, ``-ян``…) во всех падежах или по короткому словарю фамилий без
  суффикса («Цой», «Медведь»);
- **инициалы** — «И.», «И.И.», «И. И.».

Принимаются сочетания:

1. имя + отчество, при необходимости с фамилией слева или справа:
   «Иван Иванович», «Иванов Иван Иванович», «Иван Иванович Иванов»;
2. имя + фамилия и фамилия + имя: «Анна Смирнова», «Смирнова Анна»;
   слова должны быть согласованы по роду и падежу («Роза Ветров» и
   «Роман Толстого» не принимаются);
3. фамилия + инициалы и инициалы + фамилия: «Иванов И.И.», «И. И. Иванов».

Одиночные слова (только фамилия или только имя) не маскируются: слишком
велик риск задеть обычные слова.

Поддерживаются двойные имена, фамилии и отчества через дефис или любое тире
(«Анна-Мария», «Петров–Водкин», «Жан-Полевич»), запись заглавными и
строчными буквами, неразрывные пробелы и табуляция между частями, «ё» и «е».

Детектор только находит позиции ФИО; замену на плейсхолдеры выполняет
``engine``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

from repoport.masking.person_data import (
    AMBIGUOUS_NAMES,
    FEMALE_NAMES,
    MALE_NAMES,
    NAME_STEM_EXCEPTIONS,
    NOT_PATRONYMICS,
    NOT_SURNAME_ENDINGS,
    NOT_SURNAMES,
    NOUN_SURNAMES,
    PATRONYMIC_ICH,
    PATRONYMIC_PARTICLES,
    SHORT_SURNAMES,
    UNISEX_NAMES,
)

# region Род и падеж

#: Падежи: именительный, родительный, дательный, винительный,
#: творительный, предложный.
NOM, GEN, DAT, ACC, INS, PREP = "nom", "gen", "dat", "acc", "ins", "prep"
ALL_CASES: tuple[str, ...] = (NOM, GEN, DAT, ACC, INS, PREP)

#: Грамматическая форма слова: множество пар (род, падеж).
Forms = frozenset[tuple[str, str]]


def _forms(gender: str, *cases: str) -> Forms:
    """
    Строит множество форм для одного или обоих родов.

    Args:
        gender: "m", "f" или "mf" (оба рода).
        cases: падежи.

    Returns:
        Forms: множество пар (род, падеж).
    """
    return frozenset((g, case) for g in gender for case in cases)


#: Любой род и падеж: несклоняемые слова.
ANY_FORM: Forms = _forms("mf", *ALL_CASES)

# endregion


# region Нормализация и регистр

#: Дефис и тире, допустимые внутри двойного имени или фамилии.
HYPHENS = "-‐‑‒–—"
_HYPHEN_RE = re.compile(f"[{HYPHENS}]")

_CYR = "А-Яа-яЁё"
_CYR_UPPER = "А-ЯЁ"

#: Слово на кириллице (возможно, составное через дефис или тире) или инициал.
TOKEN_RE = re.compile(
    rf"(?P<init>[{_CYR_UPPER}]\.)|(?P<word>[{_CYR}]+(?:[{HYPHENS}][{_CYR}]+)*)"
)

#: Разделитель частей ФИО: пробелы и табуляция, без перевода строки.
GAP_RE = re.compile(r"[ \t     ]{1,5}")

#: Символ после инициала, при котором точка — не инициал («Т.е», «А.1»).
_NOT_AFTER_INITIAL_RE = re.compile(r"[0-9A-Za-zа-яё_]")

#: Быстрая проверка: есть ли в тексте кириллица вообще.
_HAS_CYRILLIC_RE = re.compile(f"[{_CYR}]")


def normalize(word: str) -> str:
    """
    Приводит слово к виду для поиска в словарях.

    Args:
        word: слово в исходном написании.

    Returns:
        str: нижний регистр, «ё» → «е», любое тире → «-».
    """
    return _HYPHEN_RE.sub("-", word.lower().replace("ё", "е"))


def _casing(word: str) -> str | None:
    """
    Определяет стиль регистра слова.

    Части составного слова проверяются по отдельности: «Петров-Водкин» —
    title, «ПЕТРОВ-ВОДКИН» — upper, «иван-иванов» — lower, «Иван-чай» и
    «иВАН» — None (смешанный регистр).

    Args:
        word: слово в исходном написании.

    Returns:
        str | None: "title", "upper", "lower" либо None.
    """
    styles = set()
    for part in _HYPHEN_RE.split(word):
        if part.islower():
            styles.add("lower")
        elif part.isupper():
            styles.add("upper" if len(part) > 1 else "title")
        elif part[0].isupper() and part[1:].islower():
            styles.add("title")
        else:
            return None
    if styles == {"upper"}:
        return "upper"
    if styles <= {"title", "upper"}:
        return "title"
    if styles == {"lower"}:
        return "lower"
    return None


# endregion


# region Имена: все падежные формы


def _decline_name(lemma: str, gender: str) -> dict[str, Forms]:
    """
    Строит падежные формы личного имени по его окончанию.

    Args:
        lemma: начальная форма (нормализованная).
        gender: "m", "f" или "mf".

    Returns:
        dict[str, Forms]: форма → множество (род, падеж).
    """
    result: dict[str, set[tuple[str, str]]] = {}

    def add(form: str, *cases: str) -> None:
        result.setdefault(form, set()).update(_forms(gender, *cases))

    if lemma.endswith("ия"):  # Мария, Василия (жен.)
        stem = lemma[:-2]
        add(lemma, NOM)
        add(stem + "ии", GEN, DAT, PREP)
        add(stem + "ию", ACC)
        add(stem + "ией", INS)
    elif lemma.endswith(("а", "я")):  # Анна, Никита, Илья, Катя
        stem = lemma[:-1]
        soft = lemma.endswith("я")
        add(lemma, NOM)
        add(stem + ("и" if soft or stem[-1:] in "гкхжшщч" else "ы"), GEN)
        add(stem + "е", DAT, PREP)
        add(stem + ("ю" if soft else "у"), ACC)
        add(stem + ("ей" if soft or stem[-1:] in "жшщчц" else "ой"), INS)
        if not soft:
            add(stem + "ою", INS)
    elif lemma.endswith("ий"):  # Василий
        stem = lemma[:-2]
        add(lemma, NOM)
        add(stem + "ия", GEN, ACC)
        add(stem + "ию", DAT)
        add(stem + "ием", INS)
        add(stem + "ии", PREP)
    elif lemma.endswith("й") or (lemma.endswith("ь") and gender != "f"):  # Андрей, Игорь
        stem = lemma[:-1]
        add(lemma, NOM)
        add(stem + "я", GEN, ACC)
        add(stem + "ю", DAT)
        add(stem + "ем", INS)
        add(stem + "е", PREP)
    elif lemma.endswith("ь"):  # Любовь, Нинель
        stem = lemma[:-1]
        add(lemma, NOM, ACC)
        add(stem + "и", GEN, DAT, PREP)
        add(stem + "ью", INS)
    elif lemma[-1] in "оеиуюэы" or gender == "f":
        add(lemma, *ALL_CASES)  # несклоняемые: Нелли, Нино, Отто, Кармен
    else:  # Иван, Павел → Павла, Лев → Льва
        stem = NAME_STEM_EXCEPTIONS.get(lemma, lemma)
        add(lemma, NOM)
        add(stem + "а", GEN, ACC)
        add(stem + "у", DAT)
        add(stem + ("ем" if stem[-1] in "жшщчц" else "ом"), INS)
        add(stem + "е", PREP)

    return {form: frozenset(cases) for form, cases in result.items()}


@dataclass(frozen=True)
class NameInfo:
    """
    Сведения о форме личного имени.

    Attributes:
        forms: возможные (род, падеж).
        ambiguous: имя совпадает с обычным словом («Вера», «Лев»).
    """

    forms: Forms
    ambiguous: bool


def _build_name_table() -> dict[str, NameInfo]:
    """
    Строит таблицу «форма имени → сведения» для всех имён словаря.

    Returns:
        dict[str, NameInfo]: все падежные формы.
    """
    table: dict[str, set[tuple[str, str]]] = {}
    ambiguous_forms: set[str] = set()
    for names, gender in ((MALE_NAMES, "m"), (FEMALE_NAMES, "f"), (UNISEX_NAMES, "mf")):
        for lemma in names:
            for form, forms in _decline_name(lemma, gender).items():
                table.setdefault(form, set()).update(forms)
                if lemma in AMBIGUOUS_NAMES:
                    ambiguous_forms.add(form)
    return {
        form: NameInfo(forms=frozenset(forms), ambiguous=form in ambiguous_forms)
        for form, forms in table.items()
    }


_NAME_TABLE: dict[str, NameInfo] = _build_name_table()


def first_name_info(word: str) -> NameInfo | None:
    """
    Проверяет, является ли слово формой личного имени.

    Двойное имя («Анна-Мария», «Жан-Поль») принимается, если каждая часть —
    имя и части согласуются по роду и падежу.

    Args:
        word: нормализованное слово.

    Returns:
        NameInfo | None: сведения об имени либо None.
    """
    infos = [_NAME_TABLE.get(part) for part in word.split("-")]
    if not infos or any(info is None for info in infos):
        return None
    forms = infos[0].forms
    for info in infos[1:]:
        forms &= info.forms
    if not forms:
        return None
    return NameInfo(forms=forms, ambiguous=all(info.ambiguous for info in infos))


# endregion


# region Отчества

#: -ович/-евич + падежное окончание.
_PATRONYMIC_M_RE = re.compile(r"^(?P<base>[а-я]{2,}(?:ов|ев)ич)(?P<end>|а|у|ем|е)$")
#: -овна/-евна: окончание заменяет конечное «а».
_PATRONYMIC_F_RE = re.compile(r"^(?P<base>[а-я]{2,}(?:ов|ев)н)(?P<end>а|ы|е|у|ой|ою)$")

_MALE_PATR_ENDINGS: dict[str, tuple[str, ...]] = {
    "": (NOM,), "а": (GEN, ACC), "у": (DAT,), "ем": (INS,), "е": (PREP,),
}
_FEMALE_PATR_ENDINGS: dict[str, tuple[str, ...]] = {
    "а": (NOM,), "ы": (GEN,), "е": (DAT, PREP), "у": (ACC,), "ой": (INS,), "ою": (INS,),
}

#: У отчеств на -ич с ударным окончанием творительный падеж на -ом: Ильичом.
_ICH_MALE_ENDINGS: dict[str, tuple[str, ...]] = {**_MALE_PATR_ENDINGS, "ом": (INS,)}

#: Отчества на -ич/-ична от имён на -а/-я: мужские целиком, женские без «а».
_ICH_MALE: frozenset[str] = frozenset(w for w in PATRONYMIC_ICH if w.endswith(("ич", "ыч")))
_ICH_FEMALE_STEMS: frozenset[str] = frozenset(w[:-1] for w in PATRONYMIC_ICH if w.endswith("на"))


@dataclass(frozen=True)
class PatronymicInfo:
    """
    Сведения об отчестве.

    Attributes:
        forms: возможные (род, падеж).
        strong: отчество с продуктивным суффиксом (-ович/-евич/-овна/-евна
            или -ич/-ична из словаря); тюркское отчество — не strong, оно
            не допускается в записи строчными буквами.
    """

    forms: Forms
    strong: bool


def patronymic_info(word: str) -> PatronymicInfo | None:
    """
    Проверяет, является ли слово отчеством.

    Для составного слова решает последняя часть («Жан-Полевич»,
    «Ильхам-оглы»).

    Args:
        word: нормализованное слово.

    Returns:
        PatronymicInfo | None: сведения либо None.
    """
    last = word.rsplit("-", 1)[-1]
    if "-" in word and last in PATRONYMIC_PARTICLES:
        return PatronymicInfo(_forms(PATRONYMIC_PARTICLES[last], *ALL_CASES), strong=False)

    match = _PATRONYMIC_M_RE.match(last)
    if match and match.group("base") not in NOT_PATRONYMICS:
        return PatronymicInfo(_forms("m", *_MALE_PATR_ENDINGS[match.group("end")]), strong=True)

    match = _PATRONYMIC_F_RE.match(last)
    if match and match.group("base") + "а" not in NOT_PATRONYMICS:
        return PatronymicInfo(_forms("f", *_FEMALE_PATR_ENDINGS[match.group("end")]), strong=True)

    for end, cases in _ICH_MALE_ENDINGS.items():
        if last.endswith(end) and last[: len(last) - len(end)] in _ICH_MALE:
            return PatronymicInfo(_forms("m", *cases), strong=True)
    for end, cases in _FEMALE_PATR_ENDINGS.items():
        if last.endswith(end) and last[: len(last) - len(end)] in _ICH_FEMALE_STEMS:
            return PatronymicInfo(_forms("f", *cases), strong=True)
    return None


# endregion


# region Фамилии

#: Сила признака фамилии.
STRONG, MEDIUM, WEAK = 3, 2, 1


@dataclass(frozen=True)
class SurnameInfo:
    """
    Сведения о фамилии.

    Attributes:
        strength: STRONG — типичный суффикс (-ов, -ин, -ский, -енко, -дзе,
            -ян); MEDIUM — менее надёжный суффикс (-вич, -чук, -ых, -ко,
            -берг) или словарь; WEAK — прилагательное («Толстой») или
            суффикс, частый у обычных слов (-ич, -ук, -ак, -ман, -ер).
        forms: возможные (род, падеж).
    """

    strength: int
    forms: Forms


Paradigm = tuple[tuple[re.Pattern[str], Forms], ...]


def _paradigm(suffixes: str, table: tuple[tuple[str, Forms], ...]) -> Paradigm:
    """
    Строит правила «суффикс + окончание → формы».

    Args:
        suffixes: регулярное выражение суффикса (``ов|ев|ин|ын``).
        table: пары (окончание после суффикса, формы).

    Returns:
        Paradigm: скомпилированные правила.
    """
    return tuple((re.compile(rf"(?:{suffixes}){end}$"), forms) for end, forms in table)


#: Притяжательные фамилии: Иванов, Иванова, Ивановым, Ивановой…
_POSSESSIVE = _paradigm(
    "ов|ев|ин|ын",
    (
        ("", _forms("m", NOM)),
        ("а", _forms("m", GEN, ACC) | _forms("f", NOM)),
        ("у", _forms("m", DAT) | _forms("f", ACC)),
        ("ым", _forms("m", INS)),
        ("е", _forms("m", PREP)),
        ("ой", _forms("f", GEN, DAT, INS, PREP)),
        ("ою", _forms("f", INS)),
    ),
)

#: Адъективное склонение: Чайковский, Толстой, Горький.
_ADJECTIVAL_TABLE: tuple[tuple[str, Forms], ...] = (
    ("ий", _forms("m", NOM)),
    ("ой", _forms("m", NOM) | _forms("f", GEN, DAT, INS, PREP)),
    ("ый", _forms("m", NOM)),
    ("ого", _forms("m", GEN, ACC)),
    ("ому", _forms("m", DAT)),
    ("им", _forms("m", INS)),
    ("ым", _forms("m", INS)),
    ("ом", _forms("m", PREP)),
    ("ая", _forms("f", NOM)),
    ("ую", _forms("f", ACC)),
    ("ою", _forms("f", INS)),
)
_SKIY = _paradigm("ск|цк", _ADJECTIVAL_TABLE)
_ADJECTIVAL = _paradigm("", _ADJECTIVAL_TABLE)

#: Склоняются в мужском роде, не склоняются в женском: Шостакович,
#: Ковальчук, Пастернак, Розенберг.
_MALE_DECLINABLE_TABLE: tuple[tuple[str, Forms], ...] = (
    ("", _forms("m", NOM) | _forms("f", *ALL_CASES)),
    ("а", _forms("m", GEN, ACC)),
    ("у", _forms("m", DAT)),
    ("ом", _forms("m", INS)),
    ("ем", _forms("m", INS)),
    ("е", _forms("m", PREP)),
)
_ICH = _paradigm("ович|евич", _MALE_DECLINABLE_TABLE)
_UK = _paradigm("чук|щук|юк|няк|чак", _MALE_DECLINABLE_TABLE)
#: Суффиксы, частые и у обычных слов: Бабич (кирпич), Гайдук (сундук).
_WEAK_DECLINABLE = _paradigm("ич|ук|ак|як", _MALE_DECLINABLE_TABLE)
_GERMAN_STRONG = _paradigm("берг|штейн|штерн", _MALE_DECLINABLE_TABLE)
_GERMAN_WEAK = _paradigm("ман|ер|ель", _MALE_DECLINABLE_TABLE)

#: Несклоняемые фамилии по суффиксу.
_INDECLINABLE_STRONG_RE = re.compile(r"(?:енко|швили|дзе|ели|иани|ури|ава)$")
#: Армянские фамилии склоняются в мужском роде: Григорян → Григоряна.
_ARMENIAN = _paradigm("ян|янц|унц", _MALE_DECLINABLE_TABLE)
_INDECLINABLE_MEDIUM_RE = re.compile(r"(?:ых|их|ко|ишин|ия)$")

#: Прилагательные и причастия, которые не считаются фамилиями:
#: -ный, -мый, -щий, -ший, -жий, -чий («Главный», «Уважаемый», «Ведущий»).
_NOT_ADJECTIVAL_SURNAME_RE = re.compile(
    r"(?:н|м|щ|ш|ж|ч)(?:ий|ой|ый|ого|его|ому|ему|им|ым|ом|ая|яя|ую|юю)$"
)

#: Обычные слова с «фамильными» окончаниями.
_NOT_SURNAME_WORDS: frozenset[str] = frozenset(
    """
    других таких каких своих моих твоих наших ваших этих многих всяких
    некоторых разных новых старых лишних больших малых прочих иных
    россия мария история серия линия версия компания категория
    около только легко далеко высоко глубоко широко коротко близко
    конец отец образец купец творец молодец борец певец гонец мудрец
    словно ясно так как знак чердак казак кулак маяк пиджак рюкзак
    """.split()
)


@lru_cache(maxsize=65536)
def _surname_part(part: str) -> SurnameInfo | None:
    """
    Оценивает одну часть фамилии (без дефисов).

    Args:
        part: нормализованная часть фамилии.

    Returns:
        SurnameInfo | None: сведения либо None.
    """
    if len(part) < 2 or part in _NOT_SURNAME_WORDS or is_stop_word(part):
        return None
    if part in SHORT_SURNAMES:
        return SurnameInfo(MEDIUM, ANY_FORM)
    if part in NOUN_SURNAMES:
        return SurnameInfo(MEDIUM, _forms("m", NOM) | _forms("f", *ALL_CASES))

    checks: tuple[tuple[int, Paradigm, int], ...] = (
        (STRONG, _POSSESSIVE, 2),
        (STRONG, _SKIY, 1),
    )
    for strength, paradigm, min_stem in checks:
        forms = _match_paradigm(part, paradigm, min_stem)
        if forms:
            return SurnameInfo(strength, forms)

    if len(part) >= 4 and _INDECLINABLE_STRONG_RE.search(part):
        return SurnameInfo(STRONG, ANY_FORM)
    forms = _match_paradigm(part, _ARMENIAN, 3)
    if forms:
        return SurnameInfo(STRONG, forms)

    for strength, paradigm, min_stem in (
        (MEDIUM, _ICH, 2),
        (MEDIUM, _UK, 2),
        (MEDIUM, _GERMAN_STRONG, 2),
    ):
        forms = _match_paradigm(part, paradigm, min_stem)
        if forms:
            return SurnameInfo(strength, forms)

    if len(part) >= 4 and _INDECLINABLE_MEDIUM_RE.search(part):
        return SurnameInfo(MEDIUM, ANY_FORM)

    forms = _match_paradigm(part, _WEAK_DECLINABLE, 3) or _match_paradigm(part, _GERMAN_WEAK, 3)
    if forms:
        return SurnameInfo(WEAK, forms)

    if not _NOT_ADJECTIVAL_SURNAME_RE.search(part):
        forms = _match_paradigm(part, _ADJECTIVAL, 3)
        if forms:
            return SurnameInfo(WEAK, forms)
    return None


def _match_paradigm(word: str, paradigm: Paradigm, min_stem: int) -> Forms | None:
    """
    Подбирает формы слова по парадигме.

    Args:
        word: нормализованная часть фамилии.
        paradigm: правила «суффикс + окончание → формы».
        min_stem: минимальная длина основы перед суффиксом.

    Returns:
        Forms | None: объединение подходящих форм либо None.
    """
    found: set[tuple[str, str]] = set()
    for pattern, forms in paradigm:
        match = pattern.search(word)
        if match and match.start() >= min_stem:
            found.update(forms)
    return frozenset(found) if found else None


def surname_info(word: str) -> SurnameInfo | None:
    """
    Оценивает, похоже ли слово на фамилию по суффиксу или словарю.

    Для двойной фамилии («Петров-Водкин», «Бонч-Бруевич») берётся самый
    сильный признак среди частей; формы — пересечение форм склоняемых
    частей.

    Args:
        word: нормализованное слово.

    Returns:
        SurnameInfo | None: сведения либо None.
    """
    infos = [info for info in map(_surname_part, word.split("-")) if info is not None]
    if not infos:
        return None
    forms = infos[-1].forms
    for info in infos[:-1]:
        if info.forms != ANY_FORM:
            forms = (forms & info.forms) or forms
    return SurnameInfo(strength=max(info.strength for info in infos), forms=forms)


def _plain_surname(word: str) -> bool:
    """
    Проверяет, может ли слово без признаков фамилии быть фамилией.

    Используется только в надёжном окружении: справа от «имя + отчество»
    или от имени, рядом с двумя инициалами.

    Args:
        word: нормализованное слово.

    Returns:
        bool: True, если слово не похоже на служебное или обычное слово.
    """
    last = word.rsplit("-", 1)[-1]
    if len(last) < 3 or is_stop_word(word) or is_stop_word(last):
        return False
    return not last.endswith(NOT_SURNAME_ENDINGS)


#: Падежные окончания существительных для проверки стоп-слов
#: («гражданину», «директором»).
_NOUN_ENDINGS: tuple[str, ...] = ("ами", "ями", "ам", "ям", "ах", "ях", "ом", "ем", "ой", "ей", "ою", "ею",
                                  "а", "я", "у", "ю", "е", "и", "ы")


def is_stop_word(word: str) -> bool:
    """
    Проверяет слово по списку NOT_SURNAMES с учётом падежных окончаний.

    Args:
        word: нормализованное слово.

    Returns:
        bool: True для служебных слов, должностей и обращений в любом падеже.
    """
    if word in NOT_SURNAMES:
        return True
    for end in _NOUN_ENDINGS:
        if word.endswith(end) and len(word) - len(end) >= 3:
            stem = word[: -len(end)]
            if stem in NOT_SURNAMES or stem + "ь" in NOT_SURNAMES or stem + "а" in NOT_SURNAMES:
                return True
    return False


# endregion


# region Анализ слова


@dataclass(frozen=True)
class WordInfo:
    """
    Сведения о слове: регистр и возможные роли в ФИО.

    Attributes:
        norm: нормализованная форма.
        casing: стиль регистра ("title", "upper", "lower" или None).
        name: сведения об имени.
        patronymic: сведения об отчестве.
        surname: сведения о фамилии.
        plain: слово без признаков, которое может быть фамилией в надёжном
            окружении.
        particle: род тюркской частицы отчества («оглы» — "m").
    """

    norm: str
    casing: str | None
    name: NameInfo | None = None
    patronymic: PatronymicInfo | None = None
    surname: SurnameInfo | None = None
    plain: bool = False
    particle: str | None = None

    @property
    def capitalized(self) -> bool:
        """Слово с заглавной буквы или целиком заглавными."""
        return self.casing in ("title", "upper")


@lru_cache(maxsize=65536)
def analyze_word(word: str) -> WordInfo:
    """
    Определяет возможные роли слова в ФИО.

    Args:
        word: слово в исходном написании.

    Returns:
        WordInfo: сведения о слове.
    """
    norm = normalize(word)
    if norm in PATRONYMIC_PARTICLES:
        return WordInfo(norm=norm, casing=_casing(word), particle=PATRONYMIC_PARTICLES[norm])

    head, _, last = norm.rpartition("-")
    if head and last in PATRONYMIC_PARTICLES:
        # «Ильхам-оглы»: частица пишется строчными, регистр — по имени отца.
        casing = _casing(word[: len(head)])
    else:
        casing = _casing(word)
    if casing is None:
        return WordInfo(norm=norm, casing=None)

    name = first_name_info(norm)
    patronymic = patronymic_info(norm)
    surname = surname_info(norm)
    plain = False
    if name is None and patronymic is None and surname is None:
        if head and casing != "lower" and all(
            len(part) >= 2 and part not in NOT_SURNAMES for part in norm.split("-")
        ):
            # Составная фамилия без типичных суффиксов: «Грумм-Гржимайло».
            surname = SurnameInfo(WEAK, ANY_FORM)
        else:
            plain = _plain_surname(norm)
    return WordInfo(
        norm=norm,
        casing=casing,
        name=name,
        patronymic=patronymic,
        surname=surname,
        plain=plain,
    )


# endregion


# region Цепочки токенов


@dataclass
class Token:
    """
    Слово или инициал в тексте.

    Attributes:
        start: начало в тексте.
        end: конец в тексте.
        initial: токен — инициал («И.»).
        info: сведения о слове (для инициала — None).
        patronymic: отчество, собранное из двух слов («Гусейн оглы»).
    """

    start: int
    end: int
    initial: bool
    info: WordInfo | None = None
    patronymic: PatronymicInfo | None = None

    @property
    def word(self) -> WordInfo | None:
        """Сведения о слове либо None для инициала и слова смешанного регистра."""
        if self.initial or self.info is None or self.info.casing is None:
            return None
        return self.info

    @property
    def patr(self) -> PatronymicInfo | None:
        """Отчество: собранное из двух слов или по самому слову."""
        if self.patronymic is not None:
            return self.patronymic
        word = self.word
        return word.patronymic if word is not None else None


def _is_word_char(char: str) -> bool:
    """Символ — часть идентификатора: буква, цифра или «_»."""
    return char.isalnum() or char == "_"


def tokenize(text: str) -> list[list[Token]]:
    """
    Разбивает текст на цепочки слов, разделённых только пробелами.

    Цепочка обрывается на любом другом символе: знаке препинания, переводе
    строки, цифре, латинице. Слово, примыкающее к букве, цифре или «_»
    (часть идентификатора или плейсхолдера), в цепочки не попадает.
    Инициалы могут идти вплотную: «А.С.Пушкин».

    Args:
        text: исходный текст.

    Returns:
        list[list[Token]]: цепочки токенов (не короче двух).
    """
    runs: list[list[Token]] = []
    current: list[Token] = []

    def flush() -> None:
        nonlocal current
        if len(current) >= 2:
            runs.append(current)
        current = []

    for match in TOKEN_RE.finditer(text):
        start, end = match.span()
        initial = match.group("init") is not None
        before = text[start - 1] if start > 0 else ""
        after = text[end] if end < len(text) else ""

        if before and _is_word_char(before):
            flush()
            continue
        if after and (
            _NOT_AFTER_INITIAL_RE.match(after) if initial else _is_word_char(after)
        ):
            flush()
            continue

        if current:
            prev = current[-1]
            gap = text[prev.end:start]
            joined = (gap == "" and prev.initial) or GAP_RE.fullmatch(gap) is not None
            if not joined:
                flush()

        info = None if initial else analyze_word(match.group("word"))
        current.append(Token(start=start, end=end, initial=initial, info=info))

    flush()
    return runs


def _merge_particles(run: list[Token]) -> list[Token]:
    """
    Склеивает тюркское отчество из двух слов: «Гусейн оглы».

    Args:
        run: цепочка токенов.

    Returns:
        list[Token]: цепочка, где «имя отца + частица» — один токен отчества.
    """
    result: list[Token] = []
    for token in run:
        info = token.info
        prev = result[-1] if result else None
        if (
            info is not None
            and info.particle is not None
            and prev is not None
            and prev.word is not None
            and prev.word.capitalized
            and prev.patr is None
        ):
            result[-1] = Token(
                start=prev.start,
                end=token.end,
                initial=False,
                info=prev.info,
                patronymic=PatronymicInfo(_forms(info.particle, *ALL_CASES), strong=False),
            )
        else:
            result.append(token)
    return result


# endregion


# region Поиск ФИО в цепочке


@dataclass(frozen=True)
class _Candidate:
    """Найденное ФИО: позиции первого и последнего токена, оценка, формы."""

    first: int
    last: int
    score: int
    forms: Forms = ANY_FORM


def _name_at(run: list[Token], index: int, lower_allowed: bool) -> NameInfo | None:
    """
    Возвращает сведения об имени, если токен может быть именем.

    Args:
        run: цепочка токенов.
        index: позиция токена.
        lower_allowed: допускается ли запись строчными буквами.

    Returns:
        NameInfo | None: сведения об имени либо None.
    """
    if not 0 <= index < len(run):
        return None
    word = run[index].word
    if word is None or word.name is None or run[index].patronymic is not None:
        return None
    if word.capitalized:
        return word.name
    if lower_allowed and word.casing == "lower" and not word.name.ambiguous:
        return word.name
    return None


def _name_patronymic_cores(run: list[Token]) -> list[_Candidate]:
    """
    Находит пары «имя + отчество», в том числе с двумя именами подряд.

    Args:
        run: цепочка токенов.

    Returns:
        list[_Candidate]: найденные пары.
    """
    cores: list[_Candidate] = []
    for i in range(len(run)):
        name = _name_at(run, i, lower_allowed=True)
        if name is None:
            continue
        forms, ambiguous, j = name.forms, name.ambiguous, i
        second = _name_at(run, i + 1, lower_allowed=False)
        if second is not None and i + 2 < len(run) and run[i + 2].patr is not None:
            # «Анна Мария Сергеевна»: два имени подряд.
            if forms & second.forms:
                forms, ambiguous, j = forms & second.forms, ambiguous and second.ambiguous, i + 1

        p = j + 1
        if p >= len(run):
            continue
        patr = run[p].patr
        patr_word = run[p].word
        if patr is None or patr_word is None:
            continue

        lower = run[i].word.casing == "lower" or patr_word.casing == "lower"
        if lower:
            # Строчными — только явное «имя + отчество»: «иван иванович».
            if run[i].word.casing != "lower" or patr_word.casing != "lower":
                continue
            if name.ambiguous or not patr.strong or j != i:
                continue
        elif not patr_word.capitalized:
            continue

        agreed = forms & patr.forms
        if not agreed:
            if ambiguous:
                continue
            agreed = forms | patr.forms  # опечатка в падеже не мешает маскированию
        cores.append(_Candidate(first=i, last=p, score=10, forms=agreed))
    return cores


def _surname_near_core(token: Token, forms: Forms, lower: bool, side: str) -> int:
    """
    Оценивает слово как фамилию рядом с парой «имя + отчество».

    Args:
        token: проверяемый токен.
        forms: формы пары.
        lower: пара записана строчными.
        side: "left" или "right".

    Returns:
        int: 2 — фамилия по признакам, 1 — слово без признаков (только
            справа), 0 — не фамилия.
    """
    word = token.word
    if word is None or token.patronymic is not None or word.particle is not None:
        return 0
    if lower:
        if word.casing != "lower" or word.surname is None or word.surname.strength < STRONG:
            return 0
    elif not word.capitalized:
        return 0

    if word.surname is not None:
        if word.name is not None and word.surname.strength < MEDIUM:
            return 0  # «Ким Анна Сергеевна» — да; имя без признаков фамилии — нет
        if word.patronymic is not None and word.surname.strength < MEDIUM:
            return 0
        return 2 if word.surname.forms & forms else 0
    if side == "right" and word.plain and not lower:
        return 1
    return 0


def _extend_cores(run: list[Token], cores: list[_Candidate]) -> list[_Candidate]:
    """
    Присоединяет к парам «имя + отчество» фамилию слева и/или справа.

    Слово справа не присоединяется, если оно начинает следующую пару или
    стоит прямо перед ней: в «Сидоров Иван Иванович Петров Пётр Петрович»
    «Петров» — фамилия второго человека.

    Args:
        run: цепочка токенов.
        cores: найденные пары.

    Returns:
        list[_Candidate]: пары с присоединёнными фамилиями.
    """
    starts = {core.first for core in cores}
    result: list[_Candidate] = []
    for core in cores:
        lower = run[core.first].word.casing == "lower"
        left, right = core.first - 1, core.last + 1
        left_score = _surname_near_core(run[left], core.forms, lower, "left") if left >= 0 else 0
        right_score = 0
        if right < len(run) and right not in starts and (right + 1) not in starts:
            right_score = _surname_near_core(run[right], core.forms, lower, "right")
        if right_score == 1 and left_score:
            right_score = 0  # слово без признаков не нужно, фамилия уже есть

        first = left if left_score else core.first
        last = right if right_score else core.last
        bonus = 5 if (first, last) != (core.first, core.last) else 0
        result.append(_Candidate(first=first, last=last, score=core.score + bonus, forms=core.forms))
    return result


def _name_surname_pairs(run: list[Token]) -> list[_Candidate]:
    """
    Находит пары «имя + фамилия» и «фамилия + имя» без отчества.

    Требования к фамилии зависят от надёжности имени и порядка слов:
    рядом с неоднозначным именем («Роза», «Лев») — только типичный суффикс,
    слева от имени — суффикс средней силы, справа — любой признак либо
    слово без признаков.

    Args:
        run: цепочка токенов.

    Returns:
        list[_Candidate]: найденные пары.
    """
    pairs: list[_Candidate] = []
    for i in range(len(run)):
        name = _name_at(run, i, lower_allowed=False)
        if name is None or run[i].patr is not None:
            continue
        for k, side in ((i + 1, "right"), (i - 1, "left")):
            if not 0 <= k < len(run):
                continue
            other = run[k].word
            if other is None or not other.capitalized or run[k].patronymic is not None:
                continue
            first, last = (i, k) if side == "right" else (k, i)
            surname = other.surname
            if surname is None:
                # «Александр Гордон»: фамилия без признаков — только справа от
                # надёжного имени в именительном падеже («Марка Автомобиля» — нет).
                nominative = any(case == NOM for _, case in name.forms)
                if side == "right" and other.plain and not name.ambiguous and nominative:
                    pairs.append(_Candidate(first=first, last=last, score=5, forms=name.forms))
                continue
            if other.name is not None and surname.strength < STRONG:
                continue
            if other.patronymic is not None and surname.strength < MEDIUM:
                continue
            need = STRONG if name.ambiguous else (WEAK if side == "right" else MEDIUM)
            if surname.strength < need:
                continue
            agreed = name.forms & surname.forms
            if agreed:
                pairs.append(_Candidate(first=first, last=last, score=6 + surname.strength, forms=agreed))
    return pairs


def _initials_group(run: list[Token], index: int, step: int) -> tuple[int, int] | None:
    """
    Находит группу из одного-двух инициалов.

    Args:
        run: цепочка токенов.
        index: позиция ближайшего к фамилии инициала.
        step: направление от фамилии (1 — вправо, -1 — влево).

    Returns:
        tuple[int, int] | None: (позиция дальнего инициала, число инициалов)
            либо None.
    """
    if not 0 <= index < len(run) or not run[index].initial:
        return None
    far = index + step
    if 0 <= far < len(run) and run[far].initial:
        return far, 2
    return index, 1


def _surname_initials_pairs(run: list[Token]) -> list[_Candidate]:
    """
    Находит «фамилия + инициалы» и «инициалы + фамилия».

    Фамилия без признаков принимается только рядом с двумя инициалами:
    «Л. В. Щерба», но не «М. Ад».

    Args:
        run: цепочка токенов.

    Returns:
        list[_Candidate]: найденные сочетания.
    """
    pairs: list[_Candidate] = []
    for i, token in enumerate(run):
        word = token.word
        if word is None or not word.capitalized or token.patronymic is not None:
            continue
        surname = word.surname
        if surname is not None:
            if word.name is not None and surname.strength < STRONG:
                continue
            if word.patronymic is not None and surname.strength < MEDIUM:
                continue
            strength = surname.strength
        elif word.plain:
            strength = 0
        else:
            continue

        after = _initials_group(run, i + 1, 1)
        if after is not None and (strength or after[1] == 2) and token.end < run[i + 1].start:
            pairs.append(_Candidate(first=i, last=after[0], score=7 + strength))
        before = _initials_group(run, i - 1, -1)
        if before is not None and (strength or before[1] == 2):
            pairs.append(_Candidate(first=before[0], last=i, score=7 + strength))
    return pairs


def _select(candidates: list[_Candidate]) -> list[_Candidate]:
    """
    Выбирает непересекающиеся кандидаты: сначала длинные и надёжные.

    Args:
        candidates: все кандидаты (могут пересекаться).

    Returns:
        list[_Candidate]: выбранные кандидаты в порядке следования.
    """
    ordered = sorted(candidates, key=lambda c: (-(c.last - c.first), -c.score, c.first))
    taken: set[int] = set()
    chosen: list[_Candidate] = []
    for cand in ordered:
        positions = set(range(cand.first, cand.last + 1))
        if not positions & taken:
            taken |= positions
            chosen.append(cand)
    return sorted(chosen, key=lambda c: c.first)


def find_person_spans(text: str, ignore: frozenset[str] = frozenset()) -> list[tuple[int, int]]:
    """
    Находит ФИО в тексте.

    Args:
        text: исходный текст.
        ignore: нормализованные фразы, которые не считаются ФИО
            (см. ``normalize_ignore_list``).

    Returns:
        list[tuple[int, int]]: границы найденных ФИО в порядке следования.
    """
    if not _HAS_CYRILLIC_RE.search(text):
        return []

    spans: list[tuple[int, int]] = []
    for run in tokenize(text):
        run = _merge_particles(run)
        candidates = _extend_cores(run, _name_patronymic_cores(run))
        candidates += _name_surname_pairs(run)
        candidates += _surname_initials_pairs(run)
        for cand in _select(candidates):
            start, end = run[cand.first].start, run[cand.last].end
            if ignore and normalize_phrase(text[start:end]) in ignore:
                continue
            spans.append((start, end))
    return spans


def normalize_phrase(phrase: str) -> str:
    """
    Нормализует фразу для сравнения с исключениями.

    Args:
        phrase: фраза в исходном написании.

    Returns:
        str: нижний регистр, «ё» → «е», единое тире, одиночные пробелы.
    """
    return " ".join(normalize(phrase).split())


def normalize_ignore_list(phrases: list[str] | tuple[str, ...]) -> frozenset[str]:
    """
    Готовит список исключений ``[mask].persons_ignore``.

    Args:
        phrases: фразы из настроек.

    Returns:
        frozenset[str]: нормализованные фразы.
    """
    return frozenset(normalize_phrase(phrase) for phrase in phrases if phrase.strip())


# endregion
