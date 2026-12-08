"""Тесты фильтров ложных срабатываний маскирования секретов и URL."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from repoport.masking import MaskMap, mask_text, unmask_text  # noqa: E402


class SecretAcceptTest(unittest.TestCase):
    """Проверки фильтров значений секретных ключей."""

    def assert_not_masked(self, text: str) -> None:
        """Проверяет, что текст остаётся без изменений."""
        mask_map = MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")
        masked, _ = mask_text(text, mask_map)
        self.assertEqual(masked, text)

    def assert_masked(self, text: str, value: str) -> None:
        """Проверяет маскирование значения и обратимость результата."""
        mask_map = MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")
        masked, _ = mask_text(text, mask_map)
        self.assertNotIn(value, masked)
        self.assertEqual(unmask_text(masked, mask_map), text)

    def test_dotted_references_not_masked(self) -> None:
        for text in (
            "token = config.SECRET_KEY",
            "password = self.csrf",
            "password = netForm.elements.password.value",
        ):
            with self.subTest(text=text):
                self.assert_not_masked(text)

    def test_quoted_dotted_value_still_masked(self) -> None:
        self.assert_masked('password = "config.SECRET_KEY"', "config.SECRET_KEY")

    def test_key_name_values_not_masked(self) -> None:
        for text in ("SECRET_KEY = secret_key", "ACTION_SECRET_KEY = action_secret_key"):
            with self.subTest(text=text):
                self.assert_not_masked(text)

    def test_plain_bare_secret_still_masked(self) -> None:
        self.assert_masked("password = hunter2", "hunter2")

    def test_single_identifier_reference_still_masked(self) -> None:
        self.assert_masked("token = oauth2_scheme", "oauth2_scheme")

    def test_env_dotted_value_still_masked(self) -> None:
        for text, value in (
            ("DB_PASSWORD=config.SECRET_KEY", "config.SECRET_KEY"),
            ("DB_PASSWORD=abc.def", "abc.def"),
        ):
            with self.subTest(text=text):
                self.assert_masked(text, value)

    def test_env_key_name_not_masked(self) -> None:
        self.assert_not_masked("SECRET_KEY=secret_key")

    def test_brace_values_not_masked(self) -> None:
        for text in ('token = "path={self._root_path"', 'password = "abc{def}"'):
            with self.subTest(text=text):
                self.assert_not_masked(text)

    def test_quoted_secret_still_masked(self) -> None:
        self.assert_masked('password = "kpass"', "kpass")


class HeaderAcceptTest(unittest.TestCase):
    """Проверки фильтров значений заголовков."""

    def test_self_reference_not_masked(self) -> None:
        text = 'headers = {"PRIVATE-TOKEN": self._token}'
        mask_map = MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")
        masked, _ = mask_text(text, mask_map)
        self.assertEqual(masked, text)

    def test_dotted_token_still_masked(self) -> None:
        text = 'headers = {"Authorization": "Bearer abc.def.ghi123"}'
        mask_map = MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")
        masked, _ = mask_text(text, mask_map)
        self.assertNotIn("abc.def.ghi123", masked)
        self.assertEqual(unmask_text(masked, mask_map), text)

    def test_brace_header_value_not_masked(self) -> None:
        text = 'headers = {"Authorization": "Bearer {token}"}'
        mask_map = MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")
        masked, _ = mask_text(text, mask_map)
        self.assertEqual(masked, text)


class UrlAcceptTest(unittest.TestCase):
    """Проверки фильтра шаблонов в хосте и порте URL."""

    def test_template_in_port_not_masked(self) -> None:
        text = 'url = f"http://127.0.0.1:{args.port}"'
        mask_map = MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")
        masked, _ = mask_text(text, mask_map)
        self.assertEqual(masked, text)

    def test_template_in_path_still_masked(self) -> None:
        text = "https://host/{id}"
        mask_map = MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")
        masked, _ = mask_text(text, mask_map)
        self.assertNotIn(text, masked)
        self.assertEqual(unmask_text(masked, mask_map), text)

    def test_plain_url_still_masked(self) -> None:
        text = "https://host/api"
        mask_map = MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")
        masked, _ = mask_text(text, mask_map)
        self.assertNotIn(text, masked)
        self.assertEqual(unmask_text(masked, mask_map), text)


class SecretsIgnoreTest(unittest.TestCase):
    """Проверки исключений значений из маскирования секретов."""

    def test_ignored_value_stays_verbatim(self) -> None:
        text = 'password = "Пароль"\ntoken = "значение"'
        mask_map = MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")
        masked, stats = mask_text(
            text, mask_map, secret_ignore=frozenset({"Пароль", "значение"})
        )
        self.assertEqual(masked, text)
        self.assertEqual(stats.replacements["SECRET"], 0)
        self.assertFalse(
            any(key.startswith("__MASK_SECRET_") for key in mask_map.entries)
        )

    def test_other_values_still_masked(self) -> None:
        text = 'password = "real-secret"'
        mask_map = MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")
        masked, _ = mask_text(
            text, mask_map, secret_ignore=frozenset({"Пароль", "значение"})
        )
        self.assertNotIn("real-secret", masked)
        self.assertEqual(unmask_text(masked, mask_map), text)

    def test_case_sensitive(self) -> None:
        text = 'password = "пароль"'
        mask_map = MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")
        masked, _ = mask_text(text, mask_map, secret_ignore=frozenset({"Пароль"}))
        self.assertNotIn("пароль", masked)
        self.assertEqual(unmask_text(masked, mask_map), text)

    def test_idempotent(self) -> None:
        mask_map = MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")
        masked, _ = mask_text(
            'password = "real-secret"', mask_map, secret_ignore=frozenset({"Пароль"})
        )
        twice, _ = mask_text(masked, mask_map, secret_ignore=frozenset({"Пароль"}))
        self.assertEqual(twice, masked)

    def test_default_unchanged(self) -> None:
        text = 'password = "Пароль"'
        mask_map = MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")
        masked, _ = mask_text(text, mask_map)
        self.assertNotIn("Пароль", masked)
        self.assertEqual(unmask_text(masked, mask_map), text)


if __name__ == "__main__":
    unittest.main()
