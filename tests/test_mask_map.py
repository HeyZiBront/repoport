"""Тесты хранения и очистки карты маскирования."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from repoport.masking import (  # noqa: E402
    MaskMap,
    find_unknown_placeholders,
    unmask_text,
)


class MaskMapTest(unittest.TestCase):
    """Проверки стабильности и обратимости плейсхолдеров."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / "mask_map.json"

    def test_placeholder_lifecycle(self) -> None:
        mask_map = MaskMap(path=self.path)
        first = mask_map.placeholder_for("URL", "https://one.example")
        second = mask_map.placeholder_for("URL", "https://two.example")

        self.assertEqual(first, "__MASK_URL_01__")
        self.assertEqual(second, "__MASK_URL_02__")
        self.assertEqual(mask_map.placeholder_for("URL", "https://one.example"), first)
        self.assertTrue(mask_map.save())

        loaded = MaskMap.load(self.path)
        self.assertEqual(unmask_text(first, loaded), "https://one.example")
        loaded.mark_used([first])
        self.assertEqual(loaded.prune_unused(), 1)
        self.assertEqual(loaded.counters["URL"], 2)
        self.assertEqual(loaded.placeholder_for("URL", "https://two.example"), "__MASK_URL_03__")

    def test_empty_value_stays_pending(self) -> None:
        mask_map = MaskMap(path=self.path)
        self.assertTrue(mask_map.ensure_placeholder("__MASK_SECRET_01__"))

        text = "password = __MASK_SECRET_01__"

        self.assertIsNone(mask_map.original_for("__MASK_SECRET_01__"))
        self.assertEqual(unmask_text(text, mask_map), text)
        self.assertEqual(find_unknown_placeholders(text, mask_map), ["__MASK_SECRET_01__"])
        mask_map.mark_used(["__MASK_SECRET_01__"])
        self.assertEqual(mask_map.prune_unused(), 0)


if __name__ == "__main__":
    unittest.main()
