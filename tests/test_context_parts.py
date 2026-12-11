"""Тесты разбиения контекста, manifest и объединения частей."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from repoport import CONFIG_DIR_NAME, __version__  # noqa: E402
from repoport.cli import main  # noqa: E402
from repoport.context.parser import (  # noqa: E402
    ContextFormatError,
    ParsedContext,
    parse_context,
    parse_tree_text,
)
from repoport.context.parts import (  # noqa: E402
    ContextBundle,
    ContextPart,
    load_context_source,
    manifest_payload,
    render_context_parts,
)
from repoport.context.render import (  # noqa: E402
    render_diff_markdown,
    render_file_section,
    render_markdown,
)
from repoport.masking import MaskMap  # noqa: E402
from repoport.project.collector import (  # noqa: E402
    CollectedFile,
    ProjectSnapshot,
    TreeNode,
    select_snapshot_files,
)
from repoport.project.config import GLOBAL_CONFIG_DIR_ENV  # noqa: E402
from repoport.transfer.state import Snapshot, sha256_text  # noqa: E402
from repoport.transfer.sync import sync_project  # noqa: E402

FULL_META = {"date": "09.12.2026", "time": "13:00", "id": "abc123"}
DIFF_META = {
    "date": "11.12.2026",
    "time": "00:30",
    "id": "def456",
    "base": "base456",
    "mode": "diff",
}


def _make_tree(paths: tuple[tuple[str, ...], ...]) -> tuple[TreeNode, ...]:
    """Строит дерево в порядке первого появления путей."""
    nodes: list[TreeNode] = []
    for name in dict.fromkeys(path[0] for path in paths):
        children = tuple(path[1:] for path in paths if path[0] == name and len(path) > 1)
        nodes.append(TreeNode(name, bool(children), _make_tree(children) if children else ()))
    return tuple(nodes)


def make_snapshot(*files: CollectedFile, root_name: str = "proj") -> ProjectSnapshot:
    """Создаёт согласованный snapshot с файлами в заданном порядке."""
    return ProjectSnapshot(
        root_name=root_name,
        tree=_make_tree(tuple(tuple(file.rel_path.split("/")) for file in files)),
        files=files,
    )


def read_payload(path: Path) -> dict[str, object]:
    """Читает JSON manifest теста."""
    return json.loads(path.read_text(encoding="utf-8"))


def write_payload(path: Path, payload: dict[str, object]) -> None:
    """Записывает manifest в каноническом JSON-представлении."""
    path.write_bytes(
        (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    )


def write_bundle(root: Path, bundle: ContextBundle) -> Path:
    """Записывает bundle на диск в формате, ожидаемом загрузчиком."""
    root.mkdir(parents=True, exist_ok=True)
    payload = manifest_payload(bundle)
    manifest = root / "manifest.json"
    write_payload(manifest, payload)
    (root / "tree.txt").write_bytes(bundle.tree_text.encode("utf-8"))
    for part in bundle.parts:
        (root / part.filename).write_bytes(part.text.encode("utf-8"))
    return manifest


def parse_part(bundle: ContextBundle, part: ContextPart) -> ParsedContext:
    """Разбирает часть формата 2 с именем корня из manifest."""
    return parse_context(
        part.text,
        root_name=bundle.root_name,
        embedded_tree=False,
    )


def write_v1_bundle(root: Path, bundle: ContextBundle) -> Path:
    """Создаёт эквивалентный комплект прежнего формата для проверки совместимости."""
    root.mkdir(parents=True, exist_ok=True)
    payload = manifest_payload(bundle)
    payload["format_version"] = 1
    del payload["tree"]
    manifest = root / "manifest.json"
    write_payload(manifest, payload)

    parsed_parts = [parse_part(bundle, part) for part in bundle.parts]
    all_files = tuple(
        CollectedFile(file.rel_path, file.text)
        for parsed in parsed_parts
        for file in parsed.files
    )
    full_snapshot = make_snapshot(*all_files, root_name=bundle.root_name)
    for part, parsed in zip(bundle.parts, parsed_parts):
        files = tuple(CollectedFile(file.rel_path, file.text) for file in parsed.files)
        snapshot = ProjectSnapshot(
            root_name=bundle.root_name,
            tree=(
                full_snapshot.tree
                if bundle.mode == "full"
                else make_snapshot(*files, root_name=bundle.root_name).tree
            ),
            files=files,
        )
        meta = {key: value for key, value in parsed.meta.items() if key != "version"}
        if bundle.mode == "diff":
            text = render_diff_markdown(
                snapshot,
                bundle.deleted_files if part.number == 1 else frozenset(),
                meta=meta,
            )
        else:
            text = render_markdown(snapshot, meta=meta)
        text = text.replace(f"version={__version__} ", "", 1)
        (root / part.filename).write_bytes(text.encode("utf-8"))
    return manifest


def section_bounds(text: str, root_name: str, rel_path: str) -> tuple[int, int]:
    """Возвращает границы целой файловой секции."""
    start = text.index(f"### {root_name}/{rel_path}\n")
    next_header = text.find("\n### ", start + 1)
    return start, len(text) if next_header < 0 else next_header + 1


def remove_section(text: str, root_name: str, rel_path: str) -> str:
    """Удаляет целую файловую секцию из rendered части."""
    start, end = section_bounds(text, root_name, rel_path)
    return text[:start] + text[end:]


class ContextPartsTest(unittest.TestCase):
    """Проверки рендера и roundtrip полных и diff-комплектов."""

    def test_single_full_part_when_content_fits(self) -> None:
        snapshot = make_snapshot(CollectedFile("a.py", "a = 1\n"))

        bundle = render_context_parts(snapshot, "PROMPT\n", FULL_META, 100000)

        self.assertEqual(len(bundle.parts), 1)
        part = bundle.parts[0]
        self.assertEqual(part.filename, "part-001.md")
        self.assertEqual(part.files, ("a.py",))
        parsed = parse_part(bundle, part)
        self.assertEqual(parsed.meta["split"], "true")
        self.assertEqual(parsed.meta["part"], "1")
        self.assertEqual(parsed.meta["version"], __version__)
        self.assertTrue(
            part.text.startswith(
                f"<!-- repoport: date=09.12.2026 time=13:00 version={__version__} "
                "id=abc123 split=true part=1 -->\n\n"
            )
        )
        self.assertNotIn("parts", parsed.meta)
        self.assertEqual(manifest_payload(bundle)["parts"], [{"name": "part-001.md", "files": ["a.py"]}])

    def test_single_diff_part_when_content_fits(self) -> None:
        snapshot = make_snapshot(CollectedFile("a.py", "a = 2\n"))

        bundle = render_context_parts(
            snapshot, "", DIFF_META, 100000, frozenset({"old.py"})
        )

        self.assertEqual(len(bundle.parts), 1)
        parsed = parse_part(bundle, bundle.parts[0])
        self.assertTrue(parsed.is_diff)
        self.assertEqual(parsed.base_id, "base456")
        self.assertEqual(parsed.meta["version"], __version__)
        self.assertTrue(
            bundle.parts[0].text.startswith(
                f"<!-- repoport: date=11.12.2026 time=00:30 version={__version__} "
                "id=def456 base=base456 mode=diff split=true part=1 -->\n\n"
            )
        )
        self.assertEqual(parsed.deleted_files, frozenset({"old.py"}))
        self.assertEqual(manifest_payload(bundle)["deleted"], ["old.py"])

    def test_full_split_preserves_sections_and_uses_common_tree(self) -> None:
        snapshot = make_snapshot(
            CollectedFile("app/a.py", "a = 1\n" * 10),
            CollectedFile("app/b.py", "b = 2\n" * 10),
            CollectedFile("docs/c.md", "text\n" * 10),
        )

        bundle = render_context_parts(snapshot, "", FULL_META, 250)

        self.assertGreater(len(bundle.parts), 1)
        full_tree = parse_context(render_markdown(snapshot, meta=FULL_META)).tree_files
        self.assertEqual(parse_tree_text(bundle.tree_text), full_tree)
        for part in bundle.parts:
            parsed = parse_part(bundle, part)
            self.assertNotIn("## Project tree", part.text)
            self.assertEqual(tuple(file.rel_path for file in parsed.files), part.files)
            self.assertFalse(parsed.tree_files)
            for file in parsed.files:
                original = next(item for item in snapshot.files if item.rel_path == file.rel_path)
                self.assertEqual(file.text, original.text)

    def test_diff_split_uses_common_changed_only_tree(self) -> None:
        snapshot = make_snapshot(
            CollectedFile("app/a.py", "a = 1\n" * 10),
            CollectedFile("app/b.py", "b = 2\n" * 10),
            CollectedFile("docs/c.md", "text\n" * 10),
        )

        bundle = render_context_parts(snapshot, "", DIFF_META, 180)

        self.assertGreater(len(bundle.parts), 1)
        expected_files = frozenset(path for part in bundle.parts for path in part.files)
        self.assertEqual(parse_tree_text(bundle.tree_text), expected_files)
        for part in bundle.parts:
            parsed = parse_part(bundle, part)
            self.assertNotIn("## Project tree", part.text)
            self.assertFalse(parsed.tree_files)

    def test_prompt_and_deleted_only_first(self) -> None:
        snapshot = make_snapshot(
            CollectedFile("a.py", "a\n" * 20),
            CollectedFile("b.py", "b\n" * 20),
            CollectedFile("c.py", "c\n" * 20),
        )

        bundle = render_context_parts(
            snapshot,
            "## Deleted files:\n\n```text\nprompt.md\n```\n\nОСОБЫЙ ПРОМПТ\n",
            DIFF_META,
            180,
            frozenset({"old.py", "z.py"}),
        )

        self.assertGreater(len(bundle.parts), 1)
        self.assertIn("ОСОБЫЙ ПРОМПТ", bundle.parts[0].text)
        self.assertEqual(parse_part(bundle, bundle.parts[0]).deleted_files, frozenset({"old.py", "z.py"}))
        for part in bundle.parts[1:]:
            self.assertNotIn("ОСОБЫЙ ПРОМПТ", part.text)
            self.assertNotIn("## Deleted files:", part.text)
            self.assertFalse(parse_part(bundle, part).deleted_files)
        with tempfile.TemporaryDirectory() as tmp:
            parsed = load_context_source(write_bundle(Path(tmp), bundle))
        self.assertEqual(parsed.deleted_files, frozenset({"old.py", "z.py"}))

    def test_common_identity_without_parts_meta(self) -> None:
        snapshot = make_snapshot(
            *(CollectedFile(f"file-{index}.py", "x = 1\n" * 10) for index in range(4))
        )

        bundle = render_context_parts(snapshot, "", DIFF_META, 180)

        self.assertGreater(len(bundle.parts), 1)
        for number, part in enumerate(bundle.parts, start=1):
            meta = parse_part(bundle, part).meta
            self.assertEqual(meta["id"], DIFF_META["id"])
            self.assertEqual(meta["base"], DIFF_META["base"])
            self.assertEqual(meta["part"], str(number))
            self.assertNotIn("parts", meta)

    def test_limit_includes_all_overhead(self) -> None:
        snapshot = make_snapshot(
            CollectedFile("a.py", "a\n"),
            CollectedFile("b.py", "b\n"),
            CollectedFile("c.py", "c\n"),
        )
        two_files = ProjectSnapshot(snapshot.root_name, snapshot.tree, snapshot.files[:2])
        full_meta = {**FULL_META, "split": "true", "part": "1"}
        full_text = render_markdown(two_files, "PROMPT\n", full_meta, include_tree=False)
        full_limit = len(full_text)

        exact = render_context_parts(snapshot, "PROMPT\n", FULL_META, full_limit)
        smaller = render_context_parts(snapshot, "PROMPT\n", FULL_META, full_limit - 1)

        self.assertEqual(exact.parts[0].files, ("a.py", "b.py"))
        self.assertEqual(smaller.parts[0].files, ("a.py",))
        diff_snapshot = select_snapshot_files(snapshot, frozenset({"a.py", "b.py"}))
        diff_meta = {**DIFF_META, "split": "true", "part": "1"}
        diff_text = render_diff_markdown(
            diff_snapshot,
            frozenset({"old.py"}),
            "PROMPT\n",
            diff_meta,
            include_tree=False,
        )
        diff_limit = len(diff_text)
        diff_exact = render_context_parts(
            snapshot, "PROMPT\n", DIFF_META, diff_limit, frozenset({"old.py"})
        )
        diff_smaller = render_context_parts(
            snapshot, "PROMPT\n", DIFF_META, diff_limit - 1, frozenset({"old.py"})
        )
        self.assertEqual(diff_exact.parts[0].files, ("a.py", "b.py"))
        self.assertEqual(diff_smaller.parts[0].files, ("a.py",))

    def test_partitioning_is_single_pass(self) -> None:
        snapshot = make_snapshot(
            *(CollectedFile(f"{index}.py", "x\n" * 10) for index in range(5))
        )

        ordinary = render_context_parts(snapshot, "", FULL_META, 180)
        with_ignored_count = render_context_parts(
            snapshot, "", {**FULL_META, "parts": "999"}, 180
        )

        self.assertEqual(
            [(part.filename, part.files) for part in ordinary.parts],
            [(part.filename, part.files) for part in with_ignored_count.parts],
        )
        self.assertEqual(len(manifest_payload(ordinary)["parts"]), len(ordinary.parts))
        for part in ordinary.parts:
            self.assertNotIn("parts=", part.text)

    def test_oversized_file_gets_own_part(self) -> None:
        snapshot = make_snapshot(
            CollectedFile("a.py", "small\n"),
            CollectedFile("big.py", "x" * 1000),
            CollectedFile("z.py", "small\n"),
        )

        bundle = render_context_parts(snapshot, "", FULL_META, 250)

        big_part = next(part for part in bundle.parts if "big.py" in part.files)
        self.assertEqual(big_part.files, ("big.py",))
        self.assertGreater(len(big_part.text), 250)

    def test_empty_full_snapshot_rejected(self) -> None:
        with self.assertRaises(ValueError):
            render_context_parts(make_snapshot(), "", FULL_META, 1000)

    def test_empty_diff_has_one_empty_part(self) -> None:
        bundle = render_context_parts(make_snapshot(), "", DIFF_META, 1)

        self.assertEqual(len(bundle.parts), 1)
        self.assertEqual(bundle.parts[0].files, ())
        parsed = parse_part(bundle, bundle.parts[0])
        self.assertTrue(parsed.is_diff)
        self.assertFalse(parsed.files)
        self.assertFalse(parsed.tree_files)
        self.assertEqual(bundle.tree_text, "")

    def test_deletion_only_diff_has_one_empty_content_part(self) -> None:
        bundle = render_context_parts(
            make_snapshot(), "", DIFF_META, 1, frozenset({"old.py"})
        )

        self.assertEqual(len(bundle.parts), 1)
        self.assertEqual(bundle.parts[0].files, ())
        self.assertEqual(parse_part(bundle, bundle.parts[0]).deleted_files, frozenset({"old.py"}))

    def test_single_contexts_contain_library_version(self) -> None:
        snapshot = make_snapshot(CollectedFile("a.py", "a = 1\n"))

        full = render_markdown(snapshot, meta=FULL_META)
        diff = render_diff_markdown(snapshot, frozenset(), meta=DIFF_META)

        self.assertTrue(
            full.startswith(
                f"<!-- repoport: date=09.12.2026 time=13:00 version={__version__} "
                "id=abc123 -->\n\n"
            )
        )
        self.assertTrue(
            diff.startswith(
                f"<!-- repoport: date=11.12.2026 time=00:30 version={__version__} "
                "id=def456 base=base456 mode=diff -->\n\n"
            )
        )

    def test_headings_inside_file_content_do_not_change_part_structure(self) -> None:
        content = (
            "## Project tree fake:\n\n```text\n└── fake.py\n```\n\n"
            "## Deleted files:\n\n```text\nfake.py\n```\n\n"
            "## File contents:\n\n### proj/fake.py\n"
        )
        bundle = render_context_parts(
            make_snapshot(CollectedFile("real.md", content)),
            "",
            FULL_META,
            100000,
        )

        parsed = parse_part(bundle, bundle.parts[0])

        self.assertEqual(parsed.files[0].text, content)
        self.assertEqual(parsed.files[0].rel_path, "real.md")

    def test_full_roundtrip_preserves_bytes(self) -> None:
        files = (
            CollectedFile("app/crlf.py", "a = 1\r\nb = 2\r\n"),
            CollectedFile("app/noeol.py", "x = 'Привет 🙂'  "),
            CollectedFile("app/empty.py", ""),
            CollectedFile("docs/fences.md", "````python\ntext  \n````\n"),
        )
        bundle = render_context_parts(make_snapshot(*files), "", FULL_META, 180)
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_bundle(Path(tmp), bundle)

            parsed = load_context_source(manifest)

        self.assertEqual(
            [(file.rel_path, file.text) for file in parsed.files],
            [(file.rel_path, file.text) for file in files],
        )
        self.assertFalse(parsed.is_diff)

    def test_diff_roundtrip_preserves_operations(self) -> None:
        files = (
            CollectedFile("app/a.py", "new\r\n"),
            CollectedFile("app/b.py", "no-eol  "),
        )
        bundle = render_context_parts(
            make_snapshot(*files), "", DIFF_META, 160, frozenset({"old.py"})
        )
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_bundle(Path(tmp), bundle)

            parsed = load_context_source(manifest)

        self.assertTrue(parsed.is_diff)
        self.assertEqual(parsed.base_id, "base456")
        self.assertEqual(parsed.deleted_files, frozenset({"old.py"}))
        self.assertEqual(
            [(file.rel_path, file.text) for file in parsed.files],
            [(file.rel_path, file.text) for file in files],
        )
        self.assertEqual(parsed.meta, {**DIFF_META, "version": __version__})

    def test_compensating_diff_operations_split(self) -> None:
        snapshot = make_snapshot(
            CollectedFile("a.py", "BASELINE\n" * 10),
            CollectedFile("b.py", "CHANGED\n" * 10),
            CollectedFile("c.py", "BASELINE\n" * 10),
        )
        bundle = render_context_parts(
            snapshot, "", DIFF_META, 180, frozenset({"created.py"})
        )

        self.assertGreater(len(bundle.parts), 1)
        payload = manifest_payload(bundle)
        self.assertIn("a.py", [path for part in payload["parts"] for path in part["files"]])
        self.assertEqual(payload["deleted"], ["created.py"])
        with tempfile.TemporaryDirectory() as tmp:
            parsed = load_context_source(write_bundle(Path(tmp), bundle))
        self.assertEqual(parsed.files[0].text, "BASELINE\n" * 10)
        self.assertEqual(parsed.deleted_files, frozenset({"created.py"}))

    def test_compensating_diff_bundle_sync(self) -> None:
        snapshot = make_snapshot(
            CollectedFile("a.py", "ORIGINAL\n" * 10),
            CollectedFile("b.py", "NEW\n" * 10),
        )
        bundle = render_context_parts(
            snapshot, "", DIFF_META, 180, frozenset({"new.py"})
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = write_bundle(root / "bundle", bundle)
            base_dir = root / "project"
            base_dir.mkdir()
            for rel_path, text in {
                "a.py": "CHANGED\n",
                "b.py": "OLD\n",
                "new.py": "CREATED\n",
                "keep.py": "KEEP\n",
            }.items():
                (base_dir / rel_path).write_text(text, encoding="utf-8")
            snapshot_state = Snapshot(
                "base456",
                {
                    "a.py": sha256_text("CHANGED\n"),
                    "b.py": sha256_text("OLD\n"),
                    "new.py": sha256_text("CREATED\n"),
                    "keep.py": sha256_text("KEEP\n"),
                },
                {},
            )
            parsed = load_context_source(manifest)

            report, _ = sync_project(
                parsed,
                base_dir,
                MaskMap(path=base_dir / CONFIG_DIR_NAME / "mask_map.json"),
                snapshot_state,
            )

            self.assertEqual((base_dir / "a.py").read_text(encoding="utf-8"), "ORIGINAL\n" * 10)
            self.assertEqual((base_dir / "b.py").read_text(encoding="utf-8"), "NEW\n" * 10)
            self.assertFalse((base_dir / "new.py").exists())
            self.assertEqual((base_dir / "keep.py").read_text(encoding="utf-8"), "KEEP\n")
            self.assertNotIn("keep.py", report.created + report.updated + report.deleted)

    def test_more_than_nine_parts(self) -> None:
        snapshot = make_snapshot(
            *(CollectedFile(f"{index:02d}.py", "x\n") for index in range(12))
        )

        bundle = render_context_parts(snapshot, "", FULL_META, 1)

        self.assertEqual(len(bundle.parts), 12)
        self.assertEqual(bundle.parts[9].filename, "part-010.md")
        self.assertEqual(bundle.parts[-1].filename, "part-012.md")


class ManifestValidationTest(unittest.TestCase):
    """Негативные и структурные проверки комплекта."""

    def _full_bundle(self, max_chars: int = 180) -> ContextBundle:
        """Создаёт полный bundle из двух файлов."""
        snapshot = make_snapshot(
            CollectedFile("a.py", "a = 1\n" * 10),
            CollectedFile("b.py", "b = 2\n" * 10),
        )
        return render_context_parts(snapshot, "", FULL_META, max_chars)

    def _diff_bundle(self, max_chars: int = 160) -> ContextBundle:
        """Создаёт diff-bundle из двух файлов и удаления."""
        snapshot = make_snapshot(
            CollectedFile("a.py", "a = 1\n" * 10),
            CollectedFile("b.py", "b = 2\n" * 10),
        )
        return render_context_parts(
            snapshot, "", DIFF_META, max_chars, frozenset({"old.py"})
        )

    def test_manifest_roundtrip_and_sorted_json(self) -> None:
        snapshot = make_snapshot(CollectedFile("a.py", "a = 1\n"))
        bundle = render_context_parts(
            snapshot, "", DIFF_META, 100000, frozenset({"z.py", "y.py"})
        )
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_bundle(Path(tmp), bundle)
            raw = manifest.read_bytes()
            payload = read_payload(manifest)

            self.assertEqual(
                set(payload),
                {
                    "format_version",
                    "id",
                    "root_name",
                    "base",
                    "mode",
                    "max_chars",
                    "deleted",
                    "tree",
                    "parts",
                },
            )
            self.assertEqual(payload["format_version"], 2)
            self.assertEqual(payload["tree"], "tree.txt")
            self.assertEqual(payload["deleted"], ["y.py", "z.py"])
            self.assertEqual(raw, (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))
            self.assertEqual(load_context_source(manifest).deleted_files, frozenset({"y.py", "z.py"}))

    def test_manifest_unknown_or_missing_keys_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_bundle(Path(tmp), self._full_bundle())
            original = read_payload(manifest)
            for change in ("unknown", "missing"):
                with self.subTest(change=change):
                    payload = copy.deepcopy(original)
                    if change == "unknown":
                        payload["unknown"] = True
                    else:
                        del payload["id"]
                    write_payload(manifest, payload)
                    with self.assertRaises(ContextFormatError):
                        load_context_source(manifest)

    def test_manifest_unsorted_deleted_rejected(self) -> None:
        bundle = render_context_parts(
            make_snapshot(), "", DIFF_META, 1000, frozenset({"a.py", "b.py"})
        )
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_bundle(Path(tmp), bundle)
            payload = read_payload(manifest)
            payload["deleted"] = ["b.py", "a.py"]
            write_payload(manifest, payload)

            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_missing_part_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_bundle(Path(tmp), self._full_bundle())
            (Path(tmp) / "part-001.md").unlink()

            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_duplicate_or_unsafe_part_name_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_bundle(Path(tmp), self._full_bundle(max_chars=100))
            original = read_payload(manifest)
            self.assertGreater(len(original["parts"]), 1)
            for name in ("part-001.md", "../part-002.md", "part-002.md.bak"):
                with self.subTest(name=name):
                    payload = copy.deepcopy(original)
                    payload["parts"][1]["name"] = name
                    write_payload(manifest, payload)
                    with self.assertRaises(ContextFormatError):
                        load_context_source(manifest)

    def test_invalid_manifest_types_and_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_bundle(Path(tmp), self._full_bundle())
            original = read_payload(manifest)
            changes = (
                ("format_version", True),
                ("format_version", 3),
                ("format_version", 1.0),
                ("id", ""),
                ("root_name", 1),
                ("base", 1),
                ("mode", "partial"),
                ("max_chars", True),
                ("max_chars", 0),
                ("max_chars", -1),
                ("max_chars", "100"),
                ("max_chars", 1.5),
                ("deleted", {}),
                ("parts", []),
                ("parts", {}),
            )
            for key, value in changes:
                with self.subTest(key=key, value=value):
                    payload = copy.deepcopy(original)
                    payload[key] = value
                    write_payload(manifest, payload)
                    with self.assertRaises(ContextFormatError):
                        load_context_source(manifest)

    def test_malformed_json_and_non_utf8_part_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = write_bundle(root, self._full_bundle())
            manifest.write_text("{broken", encoding="utf-8")
            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

            manifest = write_bundle(root, self._full_bundle())
            (root / "part-001.md").write_bytes(b"\xff\xfe")
            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_mismatched_identity_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = write_bundle(root, self._diff_bundle(max_chars=100))
            self.assertGreater(len(read_payload(manifest)["parts"]), 1)
            part_path = root / "part-002.md"
            original = part_path.read_text(encoding="utf-8")
            replacements = (
                ("time=00:30", "time=00:31"),
                ("id=def456", "id=other"),
                ("base=base456", "base=other"),
                ("date=11.12.2026", "date=12.12.2026"),
                (f"version={__version__}", "version=0.0.1"),
                ("mode=diff", "mode=full"),
            )
            for old, new in replacements:
                with self.subTest(old=old):
                    part_path.write_text(original.replace(old, new, 1), encoding="utf-8")
                    with self.assertRaises(ContextFormatError):
                        load_context_source(manifest)

    def test_invalid_part_number_or_parts_meta_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = write_bundle(root, self._full_bundle(max_chars=100))
            self.assertGreater(len(read_payload(manifest)["parts"]), 1)
            part_path = root / "part-002.md"
            original = part_path.read_text(encoding="utf-8")
            for old, new in (("part=2", "part=1"), ("part=2", "part=2 parts=2")):
                with self.subTest(new=new):
                    part_path.write_text(original.replace(old, new, 1), encoding="utf-8")
                    with self.assertRaises(ContextFormatError):
                        load_context_source(manifest)

    def test_missing_listed_file_section_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = self._full_bundle(max_chars=100000)
            manifest = write_bundle(root, bundle)
            part_path = root / "part-001.md"
            text = part_path.read_text(encoding="utf-8")
            part_path.write_text(remove_section(text, "proj", "b.py"), encoding="utf-8")

            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_extra_unlisted_file_section_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = write_bundle(root, self._full_bundle(max_chars=100000))
            part_path = root / "part-001.md"
            extra = render_file_section("proj", CollectedFile("extra.py", "x\n"))
            part_path.write_bytes(part_path.read_bytes() + b"\n" + extra.encode("utf-8"))

            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_reordered_file_sections_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = write_bundle(root, self._full_bundle(max_chars=100000))
            part_path = root / "part-001.md"
            text = part_path.read_text(encoding="utf-8")
            a_start, a_end = section_bounds(text, "proj", "a.py")
            b_start, b_end = section_bounds(text, "proj", "b.py")
            reordered = text[:a_start] + text[b_start:b_end] + text[a_start:a_end] + text[b_end:]
            part_path.write_text(reordered, encoding="utf-8")

            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_duplicate_file_across_parts_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_bundle(Path(tmp), self._full_bundle(max_chars=100))
            payload = read_payload(manifest)
            self.assertGreater(len(payload["parts"]), 1)
            payload["parts"][1]["files"] = payload["parts"][0]["files"]
            write_payload(manifest, payload)

            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_deleted_overlap_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_bundle(Path(tmp), self._diff_bundle())
            payload = read_payload(manifest)
            payload["deleted"] = ["a.py", "old.py"]
            write_payload(manifest, payload)

            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_v1_mismatched_full_tree_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = self._full_bundle(max_chars=100)
            manifest = write_v1_bundle(root, bundle)
            self.assertGreater(len(read_payload(manifest)["parts"]), 1)
            part_path = root / "part-002.md"
            text = part_path.read_text(encoding="utf-8")
            part_path.write_text(text.replace("└── b.py\n", "", 1), encoding="utf-8")

            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_full_tree_must_cover_all_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = write_bundle(root, self._full_bundle(max_chars=100000))
            tree_path = root / "tree.txt"
            text = tree_path.read_text(encoding="utf-8")
            tree_path.write_text(text.replace("└── b.py\n", "", 1), encoding="utf-8")

            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_missing_or_unreadable_tree_rejected(self) -> None:
        for change in ("missing", "non-utf8"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest = write_bundle(root, self._full_bundle())
                tree_path = root / "tree.txt"
                if change == "missing":
                    tree_path.unlink()
                else:
                    tree_path.write_bytes(b"\xff\xfe")

                with self.assertRaises(ContextFormatError):
                    load_context_source(manifest)

    def test_extra_file_in_common_tree_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = write_bundle(root, self._full_bundle())
            tree_path = root / "tree.txt"
            tree_path.write_text(
                tree_path.read_text(encoding="utf-8") + "└── extra.py\n",
                encoding="utf-8",
            )

            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_embedded_tree_in_v2_part_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = self._full_bundle()
            manifest = write_bundle(root, bundle)
            part_path = root / "part-001.md"
            text = part_path.read_text(encoding="utf-8")
            embedded_tree = (
                "## Project tree proj:\n\n```text\n"
                f"{bundle.tree_text}```\n\n## File contents:"
            )
            part_path.write_text(
                text.replace("## File contents:", embedded_tree, 1),
                encoding="utf-8",
            )

            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_invalid_tree_manifest_reference_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = write_bundle(root, self._full_bundle())
            original = read_payload(manifest)
            for value in ("other.txt", "../tree.txt", "", 1, None):
                with self.subTest(value=value):
                    payload = copy.deepcopy(original)
                    payload["tree"] = value
                    write_payload(manifest, payload)
                    with self.assertRaises(ContextFormatError):
                        load_context_source(manifest)
            payload = copy.deepcopy(original)
            del payload["tree"]
            write_payload(manifest, payload)
            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_missing_or_empty_v2_version_rejected(self) -> None:
        for change in ("missing", "empty"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest = write_bundle(root, self._full_bundle())
                part_path = root / "part-001.md"
                text = part_path.read_text(encoding="utf-8")
                replacement = "" if change == "missing" else "version="
                part_path.write_text(
                    text.replace(f"version={__version__}", replacement, 1),
                    encoding="utf-8",
                )

                with self.assertRaises(ContextFormatError):
                    load_context_source(manifest)

    def test_other_library_version_does_not_block_loading(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = self._diff_bundle()
            manifest = write_bundle(root, bundle)
            for part in bundle.parts:
                part_path = root / part.filename
                text = part_path.read_text(encoding="utf-8")
                part_path.write_text(
                    text.replace(f"version={__version__}", "version=0.0.1", 1),
                    encoding="utf-8",
                )

            parsed = load_context_source(manifest)

            self.assertEqual(parsed.meta["version"], "0.0.1")

    def test_v1_full_and_diff_bundles_remain_readable(self) -> None:
        for mode in ("full", "diff"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                bundle = self._full_bundle() if mode == "full" else self._diff_bundle()
                manifest = write_v1_bundle(root, bundle)

                parsed = load_context_source(manifest)

                self.assertFalse((root / "tree.txt").exists())
                self.assertNotIn("version", parsed.meta)
                self.assertEqual(parsed.is_diff, mode == "diff")
                self.assertEqual(parsed.tree_files, parse_tree_text(bundle.tree_text))
                self.assertEqual(parsed.deleted_files, bundle.deleted_files)
                self.assertEqual(
                    tuple(file.rel_path for file in parsed.files),
                    tuple(path for part in bundle.parts for path in part.files),
                )

    def test_mismatched_diff_deleted_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_bundle(Path(tmp), self._diff_bundle())
            payload = read_payload(manifest)
            payload["deleted"] = ["other.py"]
            write_payload(manifest, payload)

            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_deleted_in_later_diff_part_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = write_bundle(root, self._diff_bundle(max_chars=100))
            self.assertGreater(len(read_payload(manifest)["parts"]), 1)
            part_path = root / "part-002.md"
            text = part_path.read_text(encoding="utf-8")
            part_path.write_text(
                text.replace(
                    "## File contents:",
                    "## Deleted files:\n\n```text\nother.py\n```\n\n## File contents:",
                    1,
                ),
                encoding="utf-8",
            )

            with self.assertRaises(ContextFormatError):
                load_context_source(manifest)

    def test_direct_part_rejected_for_restore_and_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_bundle(root, self._full_bundle())
            part = root / "part-001.md"
            destination = root / "destination"
            stderr = StringIO()
            with patch.dict("os.environ", {GLOBAL_CONFIG_DIR_ENV: str(root / "global")}):
                with redirect_stdout(StringIO()), redirect_stderr(stderr):
                    restore_result = main(["-r", str(part), "--dest", str(destination)])
                    sync_result = main(["-s", str(part), "--dest", str(root)])

            self.assertEqual(restore_result, 1)
            self.assertEqual(sync_result, 1)
            self.assertIn("укажите manifest.json", stderr.getvalue())
            self.assertFalse(destination.exists())

    def test_diff_bundle_rejected_for_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = write_bundle(root, self._diff_bundle())
            destination = root / "destination"
            stderr = StringIO()

            with redirect_stdout(StringIO()), redirect_stderr(stderr):
                result = main(["-r", str(manifest), "--dest", str(destination)])

            self.assertEqual(result, 1)
            self.assertIn("Diff не подходит для восстановления проекта", stderr.getvalue())
            self.assertFalse(destination.exists())

    def test_edited_part_content_does_not_require_manifest_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = write_bundle(root, self._full_bundle(max_chars=100000))
            before = manifest.read_bytes()
            part_path = root / "part-001.md"
            text = part_path.read_text(encoding="utf-8")
            part_path.write_text(text.replace("a = 1", "a = 42", 1), encoding="utf-8")

            parsed = load_context_source(manifest)

            self.assertEqual(parsed.files[0].text, "a = 42\n" + "a = 1\n" * 9)
            self.assertEqual(manifest.read_bytes(), before)

    def test_extra_unlisted_disk_file_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = write_bundle(root, self._full_bundle())
            (root / "part-999.md").write_text("посторонний файл", encoding="utf-8")
            expected = sum(len(part.files) for part in self._full_bundle().parts)

            parsed = load_context_source(manifest)

            self.assertEqual(len(parsed.files), expected)

    def test_legacy_single_context_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.md"
            path.write_text(
                "ПРОМПТ\n\n## Древо проекта p:\n\n```text\n└── a.py\n```\n\n"
                "## Содержимое файлов:\n\n### p/a.py\n\n```python\nx = 1\n```\n",
                encoding="utf-8",
            )

            parsed = load_context_source(path)

            self.assertEqual(parsed.files[0].text, "x = 1\n")
            self.assertFalse(parsed.is_diff)


if __name__ == "__main__":
    unittest.main()
