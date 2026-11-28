"""
Сравнение детекторов ФИО на наборе tests/person_cases.py.

Запуск из корня проекта:

    python tools/compare_person_detectors.py [--show-errors]

Встроенный детектор работает всегда. Остальные запускаются, если
установлены (``pip install natasha pymorphy3 pullenti``):

- natasha   — NER-модель slovnet (тип PER);
- pymorphy3 — простая эвристика: подряд идущие слова с тегами Name/Surn/Patr;
- pullenti  — PersonReferent из Pullenti SDK.

Метрики считаются по точному совпадению границ ФИО.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.person_cases import NEGATIVE, POSITIVE  # noqa: E402


def builtin():
    from repoport.masking.persons import find_person_spans

    return lambda text: [text[a:b] for a, b in find_person_spans(text)]


def natasha():
    from natasha import NewsEmbedding, NewsNERTagger, Doc, Segmenter

    segmenter, tagger = Segmenter(), NewsNERTagger(NewsEmbedding())

    def detect(text: str) -> list[str]:
        doc = Doc(text)
        doc.segment(segmenter)
        doc.tag_ner(tagger)
        return [text[span.start:span.stop] for span in doc.spans if span.type == "PER"]

    return detect


def pymorphy3():
    import pymorphy3 as pm

    morph = pm.MorphAnalyzer()
    word_re = re.compile(r"[А-Яа-яЁё]+(?:-[А-Яа-яЁё]+)*")

    def detect(text: str) -> list[str]:
        spans, current = [], []
        for match in word_re.finditer(text):
            tags = any(t in p.tag for p in morph.parse(match.group(0))[:2] for t in ("Name", "Surn", "Patr"))
            gap_ok = not current or text[current[-1].end():match.start()].strip() == ""
            if tags and gap_ok:
                current.append(match)
                continue
            if len(current) >= 2:
                spans.append(text[current[0].start():current[-1].end()])
            current = [match] if tags else []
        if len(current) >= 2:
            spans.append(text[current[0].start():current[-1].end()])
        return spans

    return detect


def pullenti():
    from pullenti.Sdk import Sdk
    from pullenti.ner.ProcessorService import ProcessorService
    from pullenti.ner.SourceOfAnalysis import SourceOfAnalysis
    from pullenti.ner.person.PersonReferent import PersonReferent

    Sdk.initialize_all()
    processor = ProcessorService.create_processor()

    def detect(text: str) -> list[str]:
        result = processor.process(SourceOfAnalysis(text))
        return [
            text[occ.begin_char:occ.end_char + 1]
            for entity in result.entities
            if isinstance(entity, PersonReferent)
            for occ in entity.occurrence
        ]

    return detect


DETECTORS = {"builtin": builtin, "natasha": natasha, "pymorphy3": pymorphy3, "pullenti": pullenti}


def evaluate(name: str, detect, show_errors: bool) -> None:
    tp = fp = fn = 0
    errors = []
    started = time.perf_counter()
    for text, expected in POSITIVE + NEGATIVE:
        got = detect(text)
        left = list(expected)
        for item in got:
            if item in left:
                left.remove(item)
                tp += 1
            else:
                fp += 1
        fn += len(left)
        if sorted(got) != sorted(expected):
            errors.append((text, expected, got))
    elapsed = time.perf_counter() - started
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    neg_ok = sum(1 for text, _ in NEGATIVE if not detect(text))
    print(f"{name:10} P={precision:.3f} R={recall:.3f} F1={f1:.3f}  "
          f"негативы без срабатываний: {neg_ok}/{len(NEGATIVE)}  время: {elapsed * 1000:.0f} мс")
    if show_errors:
        for text, expected, got in errors:
            print(f"    {text!r}: ожидалось {expected}, найдено {got}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--show-errors", action="store_true")
    args = parser.parse_args()
    print(f"Случаев: {len(POSITIVE)} позитивных, {len(NEGATIVE)} негативных")
    for name, factory in DETECTORS.items():
        try:
            started = time.perf_counter()
            detect = factory()
            load_ms = (time.perf_counter() - started) * 1000
        except ImportError as error:
            print(f"{name:10} пропущен: {error}")
            continue
        print(f"{name:10} загрузка {load_ms:.0f} мс")
        evaluate(name, detect, args.show_errors)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
