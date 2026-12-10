"""Тесты формата контекста и безопасного восстановления проекта."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from repoport.context.parser import parse_context  # noqa: E402
from repoport.context.render import render_markdown  # noqa: E402
from repoport.project.collector import CollectedFile, ProjectSnapshot, TreeNode  # noqa: E402
from repoport.project.config import init_gitignore, read_default_text  # noqa: E402
from repoport.transfer.paths import UnsafePathError, safe_target  # noqa: E402
from repoport.transfer.restore import (  # noqa: E402
    DestinationNotEmptyError,
    restore_project,
    write_placeholder_template,
)
from repoport.transfer.state import load_restore_info, sha256_text  # noqa: E402


class RestoreTest(unittest.TestCase):
    """Проверки разбора и записи Markdown-контекста."""

    def test_roundtrip_preserves_text(self) -> None:
        files = (
            CollectedFile("app/crlf.py", "a = 1\r\nb = 2\r\n"),
            CollectedFile("app/noeol.py", "x = 1"),
            CollectedFile("empty.md", ""),
            CollectedFile("docs/fences.md", "````python\nprint(1)\n````\n"),
        )
        tree = (
            TreeNode(
                "app",
                True,
                (TreeNode("crlf.py", False), TreeNode("noeol.py", False)),
            ),
            TreeNode("docs", True, (TreeNode("fences.md", False),)),
            TreeNode("empty.md", False),
        )
        snapshot = ProjectSnapshot(root_name="proj", tree=tree, files=files)
        content = render_markdown(snapshot, meta={"id": "abc123"})

        parsed = parse_context(content)

        self.assertEqual(parsed.context_id, "abc123")
        self.assertEqual(
            [(file.rel_path, file.text) for file in parsed.files],
            [(file.rel_path, file.text) for file in files],
        )

    def test_legacy_russian_headers(self) -> None:
        parsed = parse_context(
            "## Древо проекта p:\n\n```text\n└── a.py\n```\n\n"
            "## Содержимое файлов:\n\n### p/a.py\n\n```python\nx = 1\n```\n"
        )
        self.assertEqual(parsed.files[0].text, "x = 1\n")

    def test_unsafe_paths_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp)
            for rel_path in ("../x.py", "/tmp/x.py", "..\\x.py", "C:/x.py", "a//x.py"):
                with self.subTest(rel_path=rel_path):
                    with self.assertRaises(UnsafePathError):
                        safe_target(destination, rel_path)

    def test_nonempty_destination_requires_force(self) -> None:
        parsed = parse_context(
            "## Project tree p:\n\n```text\n└── a.py\n```\n\n"
            "## File contents:\n\n### p/a.py\n\n```python\nx = 1\n```\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp)
            (destination / "keep.txt").write_text("keep", encoding="utf-8")
            with self.assertRaises(DestinationNotEmptyError):
                restore_project(parsed, destination)

            report = restore_project(parsed, destination, force=True)

            self.assertEqual(report.written, 1)
            self.assertEqual((destination / "a.py").read_text(encoding="utf-8"), "x = 1\n")
            self.assertEqual((destination / "keep.txt").read_text(encoding="utf-8"), "keep")


class RestoreBaselineTest(unittest.TestCase):
    """Проверки baseline-хешей после полного восстановления."""

    def test_restore_saves_baseline_hashes(self) -> None:
        snapshot = ProjectSnapshot(
            root_name="proj",
            tree=(TreeNode("a.py", False), TreeNode("b.py", False)),
            files=(
                CollectedFile("a.py", "a = 1\n"),
                CollectedFile("b.py", "b = 2"),
            ),
        )
        parsed = parse_context(render_markdown(snapshot, meta={"id": "abc123"}))
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp)

            restore_project(parsed, destination)
            write_placeholder_template(destination, parsed)
            info = load_restore_info(destination)

            self.assertIsNotNone(info)
            self.assertEqual(info.base, "abc123")
            self.assertEqual(info.files, frozenset({"a.py", "b.py"}))
            self.assertEqual(
                info.hashes,
                {"a.py": sha256_text("a = 1\n"), "b.py": sha256_text("b = 2")},
            )

    def test_forced_restore_replaces_baseline(self) -> None:
        first = parse_context(
            render_markdown(
                ProjectSnapshot(
                    root_name="proj",
                    tree=(TreeNode("a.py", False),),
                    files=(CollectedFile("a.py", "old\n"),),
                ),
                meta={"id": "first"},
            )
        )
        second = parse_context(
            render_markdown(
                ProjectSnapshot(
                    root_name="proj",
                    tree=(TreeNode("b.py", False),),
                    files=(CollectedFile("b.py", "new\n"),),
                ),
                meta={"id": "second"},
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp)
            restore_project(first, destination)
            write_placeholder_template(destination, first)
            (destination / "outside.py").write_text("outside\n", encoding="utf-8")

            restore_project(second, destination, force=True)
            write_placeholder_template(destination, second)
            info = load_restore_info(destination)

            self.assertIsNotNone(info)
            self.assertEqual(info.base, "second")
            self.assertEqual(info.files, frozenset({"b.py"}))
            self.assertEqual(info.hashes, {"b.py": sha256_text("new\n")})


class GitignoreInitTest(unittest.TestCase):
    """Проверки создания типового .gitignore."""

    def test_default_resource_content(self) -> None:
        expected = (
            ".repoport\n"
            ".venv\n"
            ".idea\n"
            ".vscode\n"
            ".DS_Store\n"
            "__pycache__\n"
            "venv\n"
            ".env\n"
            "dist\n"
            "build\n"
            "*.egg-info\n"
            ".mypy_cache\n"
            ".pytest_cache\n"
            ".ruff_cache\n"
        )
        content = read_default_text("gitignore.txt")

        self.assertEqual(content, expected)
        self.assertEqual(
            content.splitlines(),
            [
                ".repoport",
                ".venv",
                ".idea",
                ".vscode",
                ".DS_Store",
                "__pycache__",
                "venv",
                ".env",
                "dist",
                "build",
                "*.egg-info",
                ".mypy_cache",
                ".pytest_cache",
                ".ruff_cache",
            ],
        )

    def test_creates_default_gitignore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            target = dest / ".gitignore"

            self.assertEqual(init_gitignore(dest), target)
            self.assertTrue(target.is_file())
            self.assertEqual(
                target.read_text(encoding="utf-8"),
                read_default_text("gitignore.txt"),
            )

    def test_existing_gitignore_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            target = dest / ".gitignore"
            target.write_text("# Custom\n", encoding="utf-8")

            self.assertIsNone(init_gitignore(dest))
            self.assertEqual(target.read_text(encoding="utf-8"), "# Custom\n")

            target.unlink()
            self.assertEqual(init_gitignore(dest), target)
            self.assertIsNone(init_gitignore(dest))


if __name__ == "__main__":
    unittest.main()
