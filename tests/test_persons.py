"""
Регрессионные тесты распознавания и маскирования русских ФИО.

Запуск (без внешних зависимостей):

    python -m unittest discover -s tests -t .
"""

from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from repoport import CONFIG_DIR_NAME  # noqa: E402
from repoport.project.config import ConfigError, GLOBAL_CONFIG_DIR_ENV, load_settings  # noqa: E402
from repoport.masking import (  # noqa: E402
    MaskMap,
    compile_person_rule,
    compile_term_rules,
    mask_text,
    unmask_text,
)
from repoport.masking.engine import escape_literal_placeholders  # noqa: E402
from repoport.masking.mask_map import PLACEHOLDER_RE  # noqa: E402
from repoport.masking.persons import (  # noqa: E402
    find_person_spans,
    first_name_info,
    patronymic_info,
    surname_info,
)
from tests.person_cases import NEGATIVE, POSITIVE  # noqa: E402


def found(text: str) -> list[str]:
    """Возвращает найденные ФИО в виде фрагментов текста."""
    return [text[start:end] for start, end in find_person_spans(text)]


def new_map() -> MaskMap:
    """Создаёт пустую карту маскирования во временном каталоге."""
    return MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")


class DetectionCasesTest(unittest.TestCase):
    """Набор позитивных и негативных случаев (tests/person_cases.py)."""

    def test_positive_cases(self) -> None:
        for text, expected in POSITIVE:
            with self.subTest(text=text):
                self.assertEqual(found(text), expected)

    def test_negative_cases(self) -> None:
        for text, _ in NEGATIVE:
            with self.subTest(text=text):
                self.assertEqual(found(text), [])


class DetectionPatternsTest(unittest.TestCase):
    """Отдельные классы сложных случаев."""

    def test_all_cases_of_full_name(self) -> None:
        forms = [
            "Иванов Иван Петрович",
            "Иванова Ивана Петровича",
            "Иванову Ивану Петровичу",
            "Ивановым Иваном Петровичем",
            "Иванове Иване Петровиче",
            "Смирнова Анна Сергеевна",
            "Смирновой Анны Сергеевны",
            "Смирновой Анне Сергеевне",
            "Смирнову Анну Сергеевну",
            "Смирновой Анной Сергеевной",
        ]
        for name in forms:
            with self.subTest(name=name):
                self.assertEqual(found(f"Письмо: {name}."), [name])

    def test_orders(self) -> None:
        for name in ("Чайковский Пётр Ильич", "Пётр Ильич Чайковский", "Пётр Ильич",
                     "Пётр Чайковский", "Чайковский Пётр", "Чайковский П.И.", "П. И. Чайковский"):
            with self.subTest(name=name):
                self.assertEqual(found(name), [name])

    def test_hyphens_and_dashes(self) -> None:
        for dash in "-‐‑‒–—":
            name = f"Петров{dash}Водкин Кузьма Сергеевич"
            with self.subTest(dash=hex(ord(dash))):
                self.assertEqual(found(name), [name])

    def test_double_first_name_and_patronymic(self) -> None:
        for name in ("Анна-Мария Сергеевна Римская-Корсакова", "Анна Мария Сергеевна Иванова",
                     "Иван Жан-Полевич Дюваль", "Мамедов Рашид Гусейн оглы",
                     "Алиева Лейла Ахмед кызы", "Гасанов Эльдар Ильхам-оглы"):
            with self.subTest(name=name):
                self.assertEqual(found(name), [name])

    def test_casing(self) -> None:
        for name in ("ИВАНОВ ИВАН ИВАНОВИЧ", "ИВАНОВ Иван Иванович", "иванов иван иванович",
                     "ПЕТРОВА А.С."):
            with self.subTest(name=name):
                self.assertEqual(found(name), [name])
        # Смешанный регистр внутри слова — не имя.
        self.assertEqual(found("иВАНОВ иВАН иВАНОВИЧ"), [])
        # Строчными без отчества не маскируется: слишком много обычных слов.
        self.assertEqual(found("иван петров"), [])

    def test_whitespace(self) -> None:
        for sep in (" ", "  ", "\t", " ", " "):
            name = sep.join(("Иванов", "Иван", "Иванович"))
            with self.subTest(sep=repr(sep)):
                self.assertEqual(found(name), [name])
        # Перевод строки разрывает ФИО.
        self.assertEqual(found("Иван\nПетрович"), [])

    def test_yo(self) -> None:
        self.assertEqual(found("Пётр Семёнович Королёв"), ["Пётр Семёнович Королёв"])
        self.assertEqual(found("Петр Семенович Королев"), ["Петр Семенович Королев"])

    def test_agreement_rejects_ordinary_phrases(self) -> None:
        for text in ("Роза Ветров", "Роман Толстого", "Слава Богу", "Лев Зодиака",
                     "Марка Автомобиля", "Вера Сотрудников", "Надежда Компании"):
            with self.subTest(text=text):
                self.assertEqual(found(text), [])

    def test_identifiers_are_not_touched(self) -> None:
        for text in ("Иван_Иванович = 1", "ИвановИванИванович", "Иванов123 Иван",
                     "Иванов.Иван.Иванович", 'MSG = "Иванов\\nИван"', "#Петров_Пётр",
                     "user_Иванов Иван", "x1Иванов Иван", "__MASK_TERM_01__Иванов Иван"):
            with self.subTest(text=text):
                self.assertEqual(found(text), [])

    def test_single_words_are_not_masked(self) -> None:
        for text in ("Иванов", "спросить у Петрова", "Анна", "Иванович", "Иванов И"):
            with self.subTest(text=text):
                self.assertEqual(found(text), [])

    def test_greetings_and_roles_stay_outside(self) -> None:
        self.assertEqual(found("Уважаемый Иван Петрович!"), ["Иван Петрович"])
        self.assertEqual(found("Директор Иванов Иван Иванович"), ["Иванов Иван Иванович"])
        self.assertEqual(found("Гражданину С. М. Григорьеву"), ["С. М. Григорьеву"])
        self.assertEqual(found("Сегодня Иван Петрович придёт"), ["Иван Петрович"])

    def test_list_without_separators(self) -> None:
        self.assertEqual(
            found("Сидоров Иван Иванович Петров Пётр Петрович"),
            ["Сидоров Иван Иванович", "Петров Пётр Петрович"],
        )

    def test_word_analysis(self) -> None:
        self.assertIsNotNone(first_name_info("ильей"))  # Ильёй → нормализовано
        self.assertIsNotNone(first_name_info("анне-марии"))
        self.assertIsNotNone(patronymic_info("ильичом"))
        self.assertIsNotNone(patronymic_info("кузьминичне"))
        self.assertIsNone(patronymic_info("царевич"))
        self.assertIsNotNone(surname_info("римской-корсаковой"))
        self.assertIsNone(surname_info("гражданину"))


class MaskingIntegrationTest(unittest.TestCase):
    """Маскирование ФИО в составе mask_text и обратное восстановление."""

    SOURCE = (
        '"""Модуль поддерживает Сидоров Алексей Петрович."""\n'
        "\n"
        "# TODO(Кузнецов А.В.): переписать на asyncio\n"
        'AUTHOR = "Иванов Иван Иванович"\n'
        "ASSIGNEES = ['Петрова А.С.', \"Анна-Мария Сергеевна\"]\n"
        'DB_PASSWORD = "Пётр Петрович"\n'
        "\n"
        "def notify(user: str) -> str:\n"
        '    return f"Нет прав у {user}: обратитесь к Иванову И.И."\n'
    )

    def test_roundtrip_and_python_syntax(self) -> None:
        mask_map = new_map()
        masked, stats = mask_text(self.SOURCE, mask_map)
        for name in ("Сидоров", "Кузнецов", "Иванов", "Петрова", "Анна-Мария"):
            self.assertNotIn(name, masked)
        self.assertGreaterEqual(stats.replacements["PERSON"], 5)
        self.assertEqual(stats.replacements["SECRET"], 1)  # секрет маскируется раньше ФИО
        ast.parse(masked)  # код остаётся синтаксически корректным
        self.assertEqual(unmask_text(masked, mask_map), self.SOURCE)

    def test_idempotent_and_stable(self) -> None:
        mask_map = new_map()
        first, _ = mask_text(self.SOURCE, mask_map)
        second, _ = mask_text(first, mask_map)
        self.assertEqual(second, first)
        again, _ = mask_text(self.SOURCE, mask_map)
        self.assertEqual(again, first)

    def test_each_spelling_has_own_placeholder(self) -> None:
        mask_map = new_map()
        text = "Иванов Иван Иванович; Иванову Ивану Ивановичу; ИВАНОВ ИВАН ИВАНОВИЧ; Иванов Иван Иванович"
        masked, _ = mask_text(text, mask_map)
        placeholders = PLACEHOLDER_RE.findall(masked)
        self.assertEqual(len(placeholders), 4)
        self.assertEqual(len(set(placeholders)), 3)
        self.assertEqual(placeholders[0], placeholders[3])
        self.assertEqual(unmask_text(masked, mask_map), text)

    def test_json_stays_valid(self) -> None:
        mask_map = new_map()
        data = {"fio": "Кузнецова Анна Викторовна", "Иванов Иван": [1, 2], "note": "Анна Сергеевна\nпросила"}
        text = json.dumps(data, ensure_ascii=False, indent=2)
        masked, _ = mask_text(text, mask_map)
        self.assertNotIn("Кузнецова", masked)
        json.loads(masked)
        self.assertEqual(json.loads(unmask_text(masked, mask_map)), data)

    def test_terms_have_priority(self) -> None:
        mask_map = new_map()
        rules = compile_term_rules(["Иванов Иван Иванович"])
        masked, stats = mask_text("Автор: Иванов Иван Иванович", mask_map, rules)
        self.assertIn("__MASK_TERM_", masked)
        self.assertNotIn("__MASK_PERSON_", masked)
        self.assertEqual(stats.replacements["TERM"], 1)

    def test_existing_placeholders_are_kept(self) -> None:
        mask_map = new_map()
        text = "Пример: __MASK_PERSON_07__ — так выглядит ФИО. Автор: Петров И.И."
        escaped = escape_literal_placeholders(text, mask_map, pending=set())
        masked, _ = mask_text(escaped, mask_map)
        self.assertIn("__MASK_LITERAL_", masked)
        self.assertNotIn("Петров", masked)
        self.assertEqual(unmask_text(masked, mask_map), text)
        pending_text = "Автор: __MASK_PERSON_03__ Иванович"
        masked, stats = mask_text(pending_text, mask_map)
        self.assertEqual(masked, pending_text)
        self.assertEqual(stats.total, 0)

    def test_disabled_and_ignore(self) -> None:
        mask_map = new_map()
        text = "Анна Каренина и Иван Петрович"
        masked, _ = mask_text(text, mask_map, person_rule=None)
        self.assertEqual(masked, text)
        rule = compile_person_rule(True, ["анна  каренина"])
        masked, _ = mask_text(text, mask_map, person_rule=rule)
        self.assertTrue(masked.startswith("Анна Каренина и __MASK_PERSON_"))
        self.assertIsNone(compile_person_rule(False, ["x"]))

    def test_map_is_saved_and_restored(self) -> None:
        mask_map = new_map()
        masked, _ = mask_text("Ответственный: Голубева Ксения Аркадьевна", mask_map)
        mask_map.save()
        loaded = MaskMap.load(mask_map.path)
        self.assertIn("Голубева Ксения Аркадьевна", loaded.entries.values())
        self.assertEqual(unmask_text(masked, loaded), "Ответственный: Голубева Ксения Аркадьевна")
        again, _ = mask_text("Ответственный: Голубева Ксения Аркадьевна", loaded)
        self.assertEqual(again, masked)


#: Поля с частями ФИО: (текст, значения, которые должны быть замаскированы).
FIELD_POSITIVE: list[tuple[str, list[str]]] = [
    ('{"name": "Алина", "surname": "Морозова", "patronymic": "Игоревна"}', ["Алина", "Морозова", "Игоревна"]),
    ('User(first_name="Алина", last_name="Морозова")', ["Алина", "Морозова"]),
    ("self.surname = 'Морозова'", ["Морозова"]),
    ('surname: str = "Морозова"', ["Морозова"]),
    ('if user.lastName == "Морозова":', ["Морозова"]),
    ('userLastName = "Морозова"', ["Морозова"]),
    ('displayName = "Алина"', ["Алина"]),
    ('employee_middle_name="Игоревна"', ["Игоревна"]),
    ("SELECT * FROM users WHERE last_name = 'Петров-Водкин';", ["Петров-Водкин"]),
    ("name: Алина\nsurname: Морозова  # комментарий\n", ["Алина", "Морозова"]),
    ("people:\n  - surname: Цой\n", ["Цой"]),
    ("SURNAME=Морозова\n", ["Морозова"]),
    ("<last_name>Морозова</last_name>", ["Морозова"]),
    ("<Фамилия>Римская-Корсакова</Фамилия>", ["Римская-Корсакова"]),
    ('{"Фамилия": "Морозова", "Имя": "Алина", "Отчество": "Игоревна"}', ["Морозова", "Алина", "Игоревна"]),
    ('family_name = "Хочу-Замуж"', ["Хочу-Замуж"]),
    ('fio = "Морозова А.И."', ["Морозова А.И."]),
    ('{"name": "Анна Сергеевна"}', ["Анна Сергеевна"]),
    ('second_name = "МОРОЗОВА"', ["МОРОЗОВА"]),
]

#: Поля, которые не должны маскироваться.
FIELD_NEGATIVE: tuple[str, ...] = (
    'service_name = "Роботизация"',
    'name = "Главная"',
    "name: Москва\n",
    "name: Согласование договора\n",
    'file_name = "отчёт"',
    'filename = "Алина"',
    'username = "Алина"',
    'name = "Роза"',
    'surname = "Ivanova"',
    'name = f"{first} {last}"',
    "surname: str",
    "last_name = None",
    "surname=user.surname",
    'surname = "Не указано"',
    'first_name: "Тест"',
    'labels = {"surname": "Фамилия", "first_name": "Имя", "patronymic": "Отчество"}',
    'errors = {"last_name": "Неверный формат", "first_name": "Введите имя"}',
    'last_name = "Обязательное поле"',
    'last_name = "морозова"',
    'verbose_name = "Имя пользователя"',
    "Фамилия: обязательное поле\n",
    'surname = "Морозова123"',
)


class FieldMaskingTest(unittest.TestCase):
    """Части ФИО в полях с говорящими ключами: name, surname, «Фамилия»…"""

    def test_positive(self) -> None:
        for text, values in FIELD_POSITIVE:
            with self.subTest(text=text):
                mask_map = new_map()
                masked, _ = mask_text(text, mask_map)
                for value in values:
                    self.assertNotIn(value, masked)
                self.assertEqual(
                    sorted(v for k, v in mask_map.entries.items() if k.startswith("__MASK_PERSON_")),
                    sorted(values),
                )
                self.assertEqual(unmask_text(masked, mask_map), text)

    def test_negative(self) -> None:
        for text in FIELD_NEGATIVE:
            with self.subTest(text=text):
                masked, _ = mask_text(text, new_map())
                self.assertEqual(masked, text)

    def test_code_stays_valid(self) -> None:
        source = (
            "from dataclasses import dataclass\n\n"
            "@dataclass\n"
            "class User:\n"
            '    surname: str = "Морозова"\n'
            "    name: str = 'Алина'\n\n"
            'USERS = [{"first_name": "Алина", "last_name": "Морозова"}]\n'
            'admin = User(surname="Петров-Водкин", name="Кузьма")\n'
        )
        mask_map = new_map()
        masked, stats = mask_text(source, mask_map)
        ast.parse(masked)
        self.assertEqual(stats.replacements["PERSON"], 6)
        self.assertEqual(unmask_text(masked, mask_map), source)
        # Одно значение — один плейсхолдер в разных полях.
        self.assertEqual(masked.count(mask_map.placeholder_for("PERSON", "Морозова")), 2)

    def test_json_and_yaml_stay_valid(self) -> None:
        data = {"users": [{"name": "Алина", "surname": "Морозова", "role": "Аналитик"}]}
        text = json.dumps(data, ensure_ascii=False, indent=2)
        mask_map = new_map()
        masked, _ = mask_text(text, mask_map)
        self.assertNotIn("Морозова", masked)
        self.assertIn("Аналитик", masked)
        self.assertEqual(json.loads(unmask_text(masked, mask_map)), data)

    def test_disabled_and_ignore(self) -> None:
        text = '{"name": "Алина", "surname": "Морозова"}'
        masked, _ = mask_text(text, new_map(), person_rule=None)
        self.assertEqual(masked, text)
        masked, _ = mask_text(text, new_map(), person_rule=compile_person_rule(True, ["морозова"]))
        self.assertIn('"surname": "Морозова"', masked)
        self.assertNotIn("Алина", masked)

    def test_terms_are_case_insensitive(self) -> None:
        mask_map = new_map()
        text = "ТЕСТ, тест, Тест, тЕсТ; тестовый"
        masked, _ = mask_text(text, mask_map, compile_term_rules(["тест"]))
        self.assertEqual(masked.count("__MASK_TERM_"), 4)
        self.assertTrue(masked.endswith("тестовый"))
        self.assertEqual(unmask_text(masked, mask_map), text)


class ConfigTest(unittest.TestCase):
    """Настройки [mask].enabled, [mask].persons и [mask].persons_ignore."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.old_env = os.environ.get(GLOBAL_CONFIG_DIR_ENV)
        os.environ[GLOBAL_CONFIG_DIR_ENV] = str(self.tmp / "global")
        (self.tmp / "proj" / CONFIG_DIR_NAME).mkdir(parents=True)

    def tearDown(self) -> None:
        if self.old_env is None:
            os.environ.pop(GLOBAL_CONFIG_DIR_ENV, None)
        else:
            os.environ[GLOBAL_CONFIG_DIR_ENV] = self.old_env

    def write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_default_is_enabled(self) -> None:
        settings = load_settings(self.tmp / "proj")
        self.assertTrue(settings.mask_enabled)
        self.assertTrue(settings.mask_persons)
        self.assertEqual(settings.mask_persons_ignore, ())

    def test_project_overrides_global(self) -> None:
        self.write(
            self.tmp / "global" / "config.toml",
            '[mask]\npersons = false\npersons_ignore = ["Робот Эреб"]\n',
        )
        settings = load_settings(self.tmp / "proj")
        self.assertFalse(settings.mask_persons)
        self.assertEqual(settings.mask_persons_ignore, ("Робот Эреб",))
        self.write(self.tmp / "proj" / CONFIG_DIR_NAME / "config.toml", "[mask]\npersons = true\n")
        self.assertTrue(load_settings(self.tmp / "proj").mask_persons)

    def test_restored_masking_default_and_override(self) -> None:
        settings = load_settings(self.tmp / "proj", restored=True)
        self.assertFalse(settings.mask_enabled)

        self.write(self.tmp / "global" / "config.toml", "[mask]\nenabled = true\n")
        self.assertTrue(load_settings(self.tmp / "proj", restored=True).mask_enabled)
        self.write(self.tmp / "proj" / CONFIG_DIR_NAME / "config.toml", "[mask]\nenabled = false\n")
        self.assertFalse(load_settings(self.tmp / "proj", restored=True).mask_enabled)

    def test_invalid_value(self) -> None:
        self.write(self.tmp / "proj" / CONFIG_DIR_NAME / "config.toml", '[mask]\npersons = "yes"\n')
        with self.assertRaises(ConfigError):
            load_settings(self.tmp / "proj")


if __name__ == "__main__":
    unittest.main()
