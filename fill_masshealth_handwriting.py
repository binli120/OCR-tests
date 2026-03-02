#!/usr/bin/env python3
"""Fill a non-interactive MassHealth PDF with sample handwriting-style values.

This script uses OCR line matching to locate prompt text on each page, then
overlays generated sample answers near those prompts.
"""

from __future__ import annotations

import argparse
import csv
import difflib
import json
import re
import subprocess
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import fitz


STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "your",
    "you",
    "about",
    "what",
    "this",
    "that",
    "have",
    "has",
    "are",
    "was",
    "were",
    "their",
    "them",
    "name",
    "please",
    "print",
    "clear",
    "clearly",
}


@dataclass
class OcrLine:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    height: float


def run_command(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        stderr = proc.stderr.strip()
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\n{stderr}")
    return proc.stdout


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", text.lower())).strip()


def keywords(text: str) -> list[str]:
    toks = [t for t in normalize(text).split() if len(t) >= 3 and t not in STOPWORDS]
    return toks[:10]


def score_match(question: str, line: str) -> float:
    qn = normalize(question)
    ln = normalize(line)
    if not qn or not ln:
        return 0.0

    qk = keywords(question)
    overlap = 0.0
    if qk:
        matches = sum(1 for k in qk if k in ln)
        overlap = matches / max(1, len(qk))
    seq = difflib.SequenceMatcher(None, qn[:140], ln[:140]).ratio()
    return 0.75 * overlap + 0.25 * seq


def parse_tesseract_tsv(tsv_text: str, page_w: float, page_h: float) -> list[OcrLine]:
    rows = list(csv.DictReader(tsv_text.splitlines(), delimiter="\t"))
    if not rows:
        return []

    img_w = img_h = None
    for row in rows:
        if row.get("level") == "1":
            try:
                img_w = float(row.get("width", "0") or 0)
                img_h = float(row.get("height", "0") or 0)
            except ValueError:
                pass
            break
    if not img_w or not img_h:
        return []

    sx = page_w / img_w
    sy = page_h / img_h

    grouped: dict[tuple[str, str, str], list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        if row.get("level") != "5":
            continue
        txt = (row.get("text") or "").strip()
        if not txt:
            continue
        key = (row.get("block_num", ""), row.get("par_num", ""), row.get("line_num", ""))
        grouped[key].append(row)

    lines: list[OcrLine] = []
    for words in grouped.values():
        words = sorted(words, key=lambda r: int(r.get("word_num", "0") or 0))
        text = " ".join((w.get("text") or "").strip() for w in words).strip()
        if not text:
            continue
        lefts = [int(w.get("left", "0") or 0) for w in words]
        tops = [int(w.get("top", "0") or 0) for w in words]
        rights = [int(w.get("left", "0") or 0) + int(w.get("width", "0") or 0) for w in words]
        bottoms = [int(w.get("top", "0") or 0) + int(w.get("height", "0") or 0) for w in words]
        x0 = min(lefts) * sx
        y0 = min(tops) * sy
        x1 = max(rights) * sx
        y1 = max(bottoms) * sy
        lines.append(OcrLine(text=text, x0=x0, y0=y0, x1=x1, y1=y1, height=max(6.0, y1 - y0)))

    lines.sort(key=lambda l: (l.y0, l.x0))
    return lines


def choose_option(question_text: str, options: list[str]) -> str:
    q = normalize(question_text)
    opts = [o.strip() for o in options if isinstance(o, str) and o.strip()]
    if not opts:
        return ""

    lower_to_original = {normalize(o): o for o in opts}
    low_opts = list(lower_to_original.keys())

    if "male" in low_opts and "female" in low_opts:
        return lower_to_original["male"]
    if "yes" in low_opts and "no" in low_opts:
        if "pregnant" in q:
            return lower_to_original["no"]
        return lower_to_original["yes"]
    for bad in ("none of these", "none", "unknown"):
        for k in low_opts:
            if bad in k:
                break
        else:
            continue
        non_bad = [o for o in opts if bad not in normalize(o)]
        if non_bad:
            return non_bad[0]
    return opts[0]


def sample_answer(question_text: str, idx: int, page_no: int) -> str:
    q = normalize(question_text)
    date_today = "03/01/2026"

    rules: list[tuple[tuple[str, ...], str]] = [
        (("first name", "last name"), "Alex M Carter"),
        (("middle initial",), "M"),
        (("date of birth",), "07/14/1991"),
        (("today", "date"), date_today),
        (("email",), "alex.carter@example.com"),
        (("street address",), "123 Maple Street"),
        (("mailing address",), "PO Box 9021"),
        (("apartment",), "Unit 4B"),
        (("city",), "Boston"),
        (("state",), "MA"),
        (("zip",), "02118"),
        (("phone",), "(617) 555-0198"),
        (("social security",), "123-45-6789"),
        (("ssn",), "123-45-6789"),
        (("member id",), "MH-10024571"),
        (("language",), "English"),
        (("job title",), "Office Assistant"),
        (("employer",), "Acme Services LLC"),
        (("hours",), "40"),
        (("income",), "$2,450"),
        (("wage",), "$2,450"),
        (("amount",), "$175"),
        (("how often",), "Monthly"),
        (("relationship",), "Self"),
        (("marital",), "Single"),
        (("school",), "No"),
        (("pregnant",), "No"),
        (("disabled",), "No"),
        (("blind",), "No"),
        (("citizen",), "Yes"),
        (("signature",), "Alex Carter"),
    ]

    for terms, value in rules:
        if all(t in q for t in terms):
            return value

    if "date" in q:
        return date_today
    if "yes or no" in q:
        return "Yes"
    if "name" in q:
        return "Alex Carter"
    if "number" in q:
        return "10024571"
    return f"Sample {page_no:02d}-{idx:02d}"


def line_for_text(text: str, lines: list[OcrLine], threshold: float = 0.2) -> tuple[OcrLine | None, float]:
    best_line = None
    best_score = -1.0
    for line in lines:
        score = score_match(text, line.text)
        if score > best_score:
            best_score = score
            best_line = line
    if best_score < threshold:
        return None, best_score
    return best_line, best_score


def ensure_non_overlapping_position(
    used_positions: list[tuple[float, float]],
    x: float,
    y: float,
    min_dy: float = 7.0,
) -> tuple[float, float]:
    adjusted_y = y
    for ux, uy in used_positions:
        if abs(ux - x) < 80 and abs(uy - adjusted_y) < min_dy:
            adjusted_y = uy + min_dy
    used_positions.append((x, adjusted_y))
    return x, adjusted_y


def segment_x_for_question_id(
    line_text: str,
    line_x0: float,
    line_x1: float,
    question_id: str,
) -> tuple[float, float] | None:
    qid = question_id.strip()
    if not qid.isdigit():
        return None
    markers = list(re.finditer(r"\b(\d{1,2})\.", line_text))
    if not markers:
        return None

    target_idx = None
    for i, m in enumerate(markers):
        if m.group(1) == qid:
            target_idx = i
            break
    if target_idx is None:
        return None

    text_len = max(1, len(line_text))
    seg_start = markers[target_idx].start()
    seg_end = markers[target_idx + 1].start() if target_idx + 1 < len(markers) else text_len
    seg_start = max(0, min(seg_start, text_len))
    seg_end = max(seg_start + 1, min(seg_end, text_len))

    width = max(1.0, line_x1 - line_x0)
    x0 = line_x0 + width * (seg_start / text_len)
    x1 = line_x0 + width * (seg_end / text_len)
    return x0, x1


def answer_anchor(
    page_rect: fitz.Rect,
    line: OcrLine,
    question_id: str,
) -> tuple[float, float]:
    seg = segment_x_for_question_id(line.text, line.x0, line.x1, question_id)
    if seg:
        sx0, sx1 = seg
        x = sx0 + min(20.0, max(10.0, (sx1 - sx0) * 0.12))
    else:
        # Default to prompt area instead of forcing right-half placement.
        x = line.x0 + 14.0

    y = line.y1 + max(9.0, line.height * 1.1)
    x = min(max(10.0, x), page_rect.width - 180.0)
    y = min(max(10.0, y), page_rect.height - 8.0)
    return x, y


def build_ocr_lines_for_pages(pdf_path: Path, doc: fitz.Document, dpi: int) -> dict[int, list[OcrLine]]:
    page_lines: dict[int, list[OcrLine]] = {}
    with tempfile.TemporaryDirectory(prefix="masshealth_fill_") as tmp:
        tmp_path = Path(tmp)
        prefix = tmp_path / "page"
        run_command(
            [
                "pdftoppm",
                "-f",
                "1",
                "-l",
                str(doc.page_count),
                "-r",
                str(dpi),
                "-png",
                str(pdf_path),
                str(prefix),
            ]
        )
        images = sorted(tmp_path.glob("page-*.png"))
        if not images:
            single = Path(f"{prefix}.png")
            if single.exists():
                images = [single]

        for idx, img in enumerate(images, start=1):
            page = doc[idx - 1]
            tsv = run_command(["tesseract", str(img), "stdout", "--dpi", str(dpi), "tsv"])
            lines = parse_tesseract_tsv(tsv, page.rect.width, page.rect.height)
            page_lines[idx] = lines
    return page_lines


def main() -> None:
    parser = argparse.ArgumentParser(description="Fill MassHealth PDF with sample handwriting data.")
    parser.add_argument("--pdf", required=True, help="Input PDF path.")
    parser.add_argument("--json", required=True, help="JSON with form_items.")
    parser.add_argument("--output", required=True, help="Output PDF path.")
    parser.add_argument(
        "--font-file",
        default="/System/Library/Fonts/Supplemental/Bradley Hand Bold.ttf",
        help="Handwriting-like TTF font file path.",
    )
    parser.add_argument("--dpi", type=int, default=220, help="OCR DPI.")
    args = parser.parse_args()

    pdf_path = Path(args.pdf)
    json_path = Path(args.json)
    output_path = Path(args.output)

    with json_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    form_items = data.get("form_items", [])
    if not isinstance(form_items, list) or not form_items:
        raise RuntimeError("JSON has no form_items to process.")

    doc = fitz.open(pdf_path)
    page_lines = build_ocr_lines_for_pages(pdf_path, doc, args.dpi)

    items_by_page: dict[int, list[dict]] = defaultdict(list)
    for item in form_items:
        try:
            page_no = int(item.get("page", 0))
        except Exception:
            continue
        if page_no < 1 or page_no > doc.page_count:
            continue
        items_by_page[page_no].append(item)

    placed = 0
    skipped = 0
    for page_no in range(1, doc.page_count + 1):
        page = doc[page_no - 1]
        lines = page_lines.get(page_no, [])
        if not lines:
            continue

        used_positions: list[tuple[float, float]] = []
        items = items_by_page.get(page_no, [])
        for idx, item in enumerate(items, start=1):
            question = str(item.get("question_text", "") or "").strip()
            question_id = str(item.get("question_id", "") or "").strip()
            if not question:
                skipped += 1
                continue

            answer_type = str(item.get("answer_type", "") or "").strip().lower()
            options = item.get("options") if isinstance(item.get("options"), list) else []

            # Skip clearly instructional paragraphs that are not fill fields.
            if len(question) > 160 and not options:
                skipped += 1
                continue

            target_line, question_score = line_for_text(question, lines, threshold=0.18)
            if not target_line:
                skipped += 1
                continue

            if options:
                selected = choose_option(question, options)
                if not selected:
                    skipped += 1
                    continue
                option_line, opt_score = line_for_text(selected, lines, threshold=0.25)
                if option_line and opt_score >= 0.25:
                    x = max(8.0, option_line.x0 - 10.0)
                    y = option_line.y0 + option_line.height * 0.85
                else:
                    x = max(page.rect.width * 0.56, target_line.x1 + 8.0)
                    y = target_line.y0 + target_line.height * 0.85
                x, y = ensure_non_overlapping_position(used_positions, x, y)
                page.insert_text(
                    fitz.Point(x, y),
                    "x",
                    fontname="F0",
                    fontfile=args.font_file,
                    fontsize=11,
                    color=(0.1, 0.1, 0.1),
                )
                placed += 1
                continue

            if "unknown" in answer_type and not options:
                skipped += 1
                continue

            answer = sample_answer(question, idx, page_no)
            x, y = answer_anchor(page.rect, target_line, question_id)

            # Known high-value field: keep name inside first cell on page 3.
            if (
                page_no == 3
                and "first name, middle name, last name, and suffix" in normalize(question)
            ):
                x = max(16.0, target_line.x0 + 14.0)
                y = min(page.rect.height - 8.0, target_line.y1 + 10.0)

            x, y = ensure_non_overlapping_position(used_positions, x, y)

            page.insert_text(
                fitz.Point(x, y),
                answer,
                fontname="F0",
                fontfile=args.font_file,
                fontsize=9,
                color=(0.08, 0.08, 0.08),
            )
            placed += 1

    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(output_path)
    doc.close()
    print(f"Output: {output_path}")
    print(f"Placed entries: {placed}")
    print(f"Skipped items: {skipped}")


if __name__ == "__main__":
    main()
