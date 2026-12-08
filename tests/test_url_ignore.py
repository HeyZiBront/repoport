"""Тесты белого списка URL и его интеграции с маскированием."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from repoport.masking import MaskMap, compile_term_rules, mask_text, unmask_text  # noqa: E402
from repoport.masking.url_ignore import compile_url_ignore, is_url_ignored  # noqa: E402


URLS = (
    "https://stack.example/r100",
    "http://localhost:8080/api/heartbeat",
    "http://localhost:8080",
    "https://session-keeper.example/stack/R100M01",
)


def new_map() -> MaskMap:
    """Создаёт пустую карту маскирования во временном каталоге."""
    return MaskMap(path=Path(tempfile.mkdtemp()) / "mask_map.json")


class UrlIgnoreRuleTest(unittest.TestCase):
    """Проверки компиляции правил и сопоставления URL."""

    def test_exact_url_match(self) -> None:
        url = "http://localhost:8080/api/heartbeat"
        rule = compile_url_ignore([url])

        self.assertTrue(is_url_ignored(url, rule))
        self.assertFalse(is_url_ignored(url + "/", rule))
        self.assertFalse(is_url_ignored("http://localhost:8080", rule))

    def test_exact_url_case_sensitive(self) -> None:
        rule = compile_url_ignore(["http://localhost:8080"])

        self.assertFalse(is_url_ignored("HTTP://LOCALHOST:8080", rule))

    def test_host_exact_and_port_ignored(self) -> None:
        rule = compile_url_ignore(["localhost"])

        self.assertTrue(is_url_ignored("http://localhost:8080", rule))
        self.assertTrue(is_url_ignored("http://localhost:8080/api/heartbeat", rule))
        self.assertFalse(is_url_ignored("http://otherhost/", rule))

    def test_host_case_insensitive(self) -> None:
        rule = compile_url_ignore(["Stack.Example"])

        self.assertEqual(rule.host_patterns, ("stack.example",))
        self.assertTrue(is_url_ignored("https://stack.example/r100", rule))

    def test_host_wildcard(self) -> None:
        rule = compile_url_ignore(["*.example"])
        self.assertTrue(is_url_ignored("https://stack.example/r100", rule))
        self.assertTrue(
            is_url_ignored("https://session-keeper.example/stack/R100M01", rule)
        )

        exact = compile_url_ignore(["example.com"])
        self.assertFalse(is_url_ignored("http://a.example.com/", exact))

        wildcard = compile_url_ignore(["*.example.com"])
        self.assertTrue(is_url_ignored("http://a.example.com/", wildcard))
        self.assertTrue(is_url_ignored("http://a.b.example.com/", wildcard))
        self.assertFalse(is_url_ignored("http://example.com/", wildcard))

    def test_host_userinfo_and_no_scheme(self) -> None:
        rule = compile_url_ignore(["localhost"])

        self.assertTrue(is_url_ignored("http://user:pass@localhost:8080/x", rule))
        self.assertFalse(is_url_ignored("localhost:8080/x", rule))

    def test_empty_entries(self) -> None:
        for entries in ([], ["", " ", "\t"]):
            with self.subTest(entries=entries):
                rule = compile_url_ignore(entries)
                self.assertEqual(rule.exact_urls, frozenset())
                self.assertEqual(rule.host_patterns, ())
                self.assertFalse(is_url_ignored(URLS[0], rule))

    def test_duplicates_removed(self) -> None:
        rule = compile_url_ignore(["LocalHost", "localhost", "*.Example", "*.example"])

        self.assertEqual(rule.host_patterns, ("localhost", "*.example"))


class UrlIgnoreMaskingTest(unittest.TestCase):
    """Интеграция белого списка URL с движком маскирования."""

    def test_ignored_urls_stay_verbatim(self) -> None:
        text = "\n".join(URLS)
        mask_map = new_map()

        masked, stats = mask_text(
            text,
            mask_map,
            url_ignore=compile_url_ignore(["localhost", "*.example"]),
        )

        self.assertEqual(masked, text)
        self.assertEqual(stats.replacements["URL"], 0)
        self.assertFalse(
            any(key.startswith("__MASK_URL_") for key in mask_map.entries)
        )

    def test_other_urls_still_masked(self) -> None:
        text = "https://internal.example.org/x"
        mask_map = new_map()

        masked, _ = mask_text(
            text,
            mask_map,
            url_ignore=compile_url_ignore(["localhost", "*.example"]),
        )

        self.assertNotEqual(masked, text)
        self.assertNotIn(text, masked)
        self.assertEqual(unmask_text(masked, mask_map), text)

    def test_exact_url_entry(self) -> None:
        url = "http://localhost:8080"
        text = f"{url} {url}/"
        mask_map = new_map()

        masked, _ = mask_text(
            text,
            mask_map,
            url_ignore=compile_url_ignore([url]),
        )

        self.assertEqual(
            masked,
            f"{url} {mask_map.placeholder_for('URL', url + '/')}",
        )

    def test_idempotent(self) -> None:
        text = "\n".join(URLS)
        mask_map = new_map()
        rule = compile_url_ignore(["localhost", "*.example"])

        first, _ = mask_text(text, mask_map, url_ignore=rule)
        second, _ = mask_text(first, mask_map, url_ignore=rule)
        again, _ = mask_text(text, mask_map, url_ignore=rule)

        self.assertEqual(second, first)
        self.assertEqual(again, first)

    def test_terms_still_apply(self) -> None:
        text = "http://localhost:8080/api/heartbeat"
        mask_map = new_map()

        masked, stats = mask_text(
            text,
            mask_map,
            compile_term_rules(["localhost"]),
            url_ignore=compile_url_ignore(["localhost"]),
        )

        self.assertIn("__MASK_TERM_", masked)
        self.assertEqual(stats.replacements["URL"], 0)
        self.assertEqual(stats.replacements["TERM"], 1)
        self.assertEqual(unmask_text(masked, mask_map), text)

    def test_default_unchanged(self) -> None:
        text = "\n".join(URLS)
        mask_map = new_map()

        masked, stats = mask_text(text, mask_map)

        self.assertEqual(stats.replacements["URL"], len(URLS))
        for url in URLS:
            self.assertNotIn(url, masked)
        self.assertEqual(unmask_text(masked, mask_map), text)
