"""Тесты маскирования hostname по точным именам и wildcard-шаблонам."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from repoport.masking import (
    MaskMap,
    compile_host_rules,
    compile_term_rules,
    compile_url_ignore,
    mask_text,
    unmask_text,
)
from repoport.masking.mask_map import FORMAT_VERSION


class HostMaskingTest(unittest.TestCase):
    """Проверки правила HOST и его взаимодействия с движком."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.mask_map = MaskMap(path=Path(self.tmp.name) / "mask_map.json")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def mask(self, text: str, entries: list[str]) -> str:
        """Маскирует текст только автоматическими правилами и HOST."""
        masked, _ = mask_text(
            text,
            self.mask_map,
            person_rule=None,
            host_rule=compile_host_rules(entries),
        )
        return masked

    def test_compile_empty_and_duplicates(self) -> None:
        rule = compile_host_rules(
            ["", " ", " Example.COM ", "example.com", "*.Example.com", "*.example.com"]
        )

        self.assertEqual(rule.patterns, ("example.com", "*.example.com"))

    def test_exact_host_and_single_label(self) -> None:
        masked = self.mask("example.com localhost other.com", ["example.com", "localhost"])

        self.assertEqual(masked, "__MASK_HOST_01__ __MASK_HOST_02__ other.com")

    def test_wildcard_subdomains_not_bare_domain(self) -> None:
        masked = self.mask(
            "example.com api.example.com deep.api.example.com", ["*.example.com"]
        )

        self.assertEqual(
            masked,
            "example.com __MASK_HOST_01__ __MASK_HOST_02__",
        )

    def test_question_mark_wildcard(self) -> None:
        masked = self.mask("api1.example.com api12.example.com", ["api?.example.com"])

        self.assertEqual(masked, "__MASK_HOST_01__ api12.example.com")

    def test_exact_pattern_does_not_match_suffix(self) -> None:
        masked = self.mask("api.example.com sub.api.example.com", ["api.example.com"])

        self.assertEqual(masked, "__MASK_HOST_01__ sub.api.example.com")

    def test_host_replaced_whole_preserves_syntax(self) -> None:
        text = "Host(`cs-1.api.tbank.ru`, `cs-2.api.tbank.ru`)"

        masked = self.mask(text, ["*.tbank.ru"])

        self.assertEqual(masked, "Host(`__MASK_HOST_01__`, `__MASK_HOST_02__`)")

    def test_port_and_path_preserved(self) -> None:
        masked = self.mask("api.example.com:8443/path", ["api.example.com"])

        self.assertEqual(masked, "__MASK_HOST_01__:8443/path")

    def test_case_insensitive_match_and_exact_restore(self) -> None:
        text = "API.Example.COM api.example.com"

        masked = self.mask(text, ["API.EXAMPLE.COM"])

        self.assertEqual(masked, "__MASK_HOST_01__ __MASK_HOST_02__")
        self.assertEqual(unmask_text(masked, self.mask_map), text)

    def test_full_url_keeps_url_kind(self) -> None:
        text = "https://api.example.com/path"

        masked, stats = mask_text(
            text,
            self.mask_map,
            person_rule=None,
            host_rule=compile_host_rules(["*.example.com"]),
        )

        self.assertEqual(masked, "__MASK_URL_01__")
        self.assertEqual(stats.replacements["URL"], 1)
        self.assertEqual(stats.replacements["HOST"], 0)
        self.assertEqual(unmask_text(masked, self.mask_map), text)

    def test_ignored_url_has_priority(self) -> None:
        text = "https://api.example.com/path"

        masked, stats = mask_text(
            text,
            self.mask_map,
            person_rule=None,
            url_ignore=compile_url_ignore(["*.example.com"]),
            host_rule=compile_host_rules(["*.example.com"]),
        )

        self.assertEqual(masked, text)
        self.assertEqual(stats.total, 0)

    def test_hosts_apply_before_terms(self) -> None:
        masked, stats = mask_text(
            "api.example.com",
            self.mask_map,
            term_rules=compile_term_rules(["api"]),
            person_rule=None,
            host_rule=compile_host_rules(["api.example.com"]),
        )

        self.assertEqual(masked, "__MASK_HOST_01__")
        self.assertEqual(stats.replacements["HOST"], 1)
        self.assertEqual(stats.replacements["TERM"], 0)

    def test_email_and_secret_rules_keep_priority(self) -> None:
        text = 'admin@example.com password = "api.example.com"'

        masked, stats = mask_text(
            text,
            self.mask_map,
            person_rule=None,
            host_rule=compile_host_rules(["example.com", "api.example.com"]),
        )

        self.assertEqual(masked, '__MASK_EMAIL_01__ password = "__MASK_SECRET_01__"')
        self.assertEqual(stats.replacements["HOST"], 0)
        self.assertEqual(unmask_text(masked, self.mask_map), text)

    def test_idempotent_and_unmask(self) -> None:
        text = "api.example.com api.example.com localhost"
        rule = compile_host_rules(["api.example.com", "localhost"])

        masked, stats = mask_text(text, self.mask_map, person_rule=None, host_rule=rule)
        twice, _ = mask_text(masked, self.mask_map, person_rule=None, host_rule=rule)

        self.assertEqual(masked, "__MASK_HOST_01__ __MASK_HOST_01__ __MASK_HOST_02__")
        self.assertEqual(stats.replacements["HOST"], 3)
        self.assertEqual(twice, masked)
        self.assertEqual(unmask_text(masked, self.mask_map), text)
        self.assertEqual(FORMAT_VERSION, 1)

    def test_empty_rule_keeps_text_unchanged(self) -> None:
        text = "example.com localhost"

        masked, stats = mask_text(
            text,
            self.mask_map,
            person_rule=None,
            host_rule=compile_host_rules([]),
        )

        self.assertEqual(masked, text)
        self.assertEqual(stats.total, 0)
        self.assertEqual(self.mask_map.entries, {})

    def test_placeholder_is_not_remasked(self) -> None:
        text = "__MASK_HOST_99__"

        masked = self.mask(text, ["*"])

        self.assertEqual(masked, text)


if __name__ == "__main__":
    unittest.main()
