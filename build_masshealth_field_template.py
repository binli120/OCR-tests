#!/usr/bin/env python3
"""Build a coordinate field template for a non-interactive MassHealth PDF.

Outputs:
- JSON template with field locations/types/options
- Optional preview PDF with placeholder marks and IDs
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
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
    "name",
    "please",
    "print",
    "clearly",
    "optional",
    "if",
    "or",
    "to",
    "do",
    "does",
}


@dataclass
class Word:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float


@dataclass
class Line:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    words: list[Word]


@dataclass
class PageData:
    width: float
    height: float
    lines: list[Line]
    words: list[Word]


def run_command(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\n{proc.stderr.strip()}")
    return proc.stdout


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", text.lower())).strip()


def keywords(text: str) -> list[str]:
    return [t for t in normalize(text).split() if len(t) >= 3 and t not in STOPWORDS][:12]


def score_match(query: str, candidate: str) -> float:
    qn = normalize(query)
    cn = normalize(candidate)
    if not qn or not cn:
        return 0.0
    qk = keywords(query)
    if not qk:
        return 0.0
    overlap = sum(1 for k in qk if k in cn) / max(1, len(qk))
    prefix_bonus = 0.15 if cn.startswith(qk[0]) else 0.0
    return min(1.0, overlap + prefix_bonus)


def parse_bbox_layout(xml_text: str) -> dict[int, PageData]:
    root = ET.fromstring(xml_text)
    pages: dict[int, PageData] = {}
    page_nodes = list(root.findall(".//{*}page"))
    for p_idx, page in enumerate(page_nodes, start=1):
        width = float(page.attrib.get("width", "612"))
        height = float(page.attrib.get("height", "792"))
        lines: list[Line] = []
        all_words: list[Word] = []
        for ln in page.findall(".//{*}line"):
            words: list[Word] = []
            for w in ln.findall("{*}word"):
                txt = (w.text or "").strip()
                if not txt:
                    continue
                word = Word(
                    text=txt,
                    x0=float(w.attrib.get("xMin", "0")),
                    y0=float(w.attrib.get("yMin", "0")),
                    x1=float(w.attrib.get("xMax", "0")),
                    y1=float(w.attrib.get("yMax", "0")),
                )
                words.append(word)
                all_words.append(word)
            if not words:
                continue
            text = " ".join(w.text for w in words)
            lines.append(
                Line(
                    text=text,
                    x0=float(ln.attrib.get("xMin", str(words[0].x0))),
                    y0=float(ln.attrib.get("yMin", str(words[0].y0))),
                    x1=float(ln.attrib.get("xMax", str(words[-1].x1))),
                    y1=float(ln.attrib.get("yMax", str(words[-1].y1))),
                    words=words,
                )
            )
        lines.sort(key=lambda l: (l.y0, l.x0))
        pages[p_idx] = PageData(width=width, height=height, lines=lines, words=all_words)
    return pages


def choose_best_line(question_text: str, lines: list[Line]) -> tuple[Line | None, float]:
    best_line = None
    best_score = 0.0
    for line in lines:
        s = score_match(question_text, line.text)
        if s > best_score:
            best_score = s
            best_line = line
    return best_line, best_score


def overlap_ratio(a0: float, a1: float, b0: float, b1: float) -> float:
    left = max(a0, b0)
    right = min(a1, b1)
    if right <= left:
        return 0.0
    return (right - left) / max(1.0, min(a1 - a0, b1 - b0))


def text_input_rect(line: Line, page: PageData) -> tuple[list[float], list[float]]:
    row_peers = [
        l
        for l in page.lines
        if l is not line and abs(l.y0 - line.y0) <= 1.6 and abs(l.y1 - line.y1) <= 2.0
    ]
    right_peers = [l for l in row_peers if l.x0 > line.x0]
    right_bound = min((l.x0 for l in right_peers), default=page.width - 18.0) - 5.0
    right_bound = max(right_bound, line.x0 + 80.0)

    below = [
        l
        for l in page.lines
        if l.y0 > line.y1 + 1.0 and overlap_ratio(line.x0, right_bound, l.x0, l.x1) >= 0.15
    ]
    next_y = min((l.y0 for l in below), default=line.y1 + 19.0)

    x0 = max(8.0, line.x0 + 6.0)
    y0 = min(page.height - 12.0, line.y1 + 1.8)
    x1 = min(page.width - 8.0, right_bound)
    y1 = min(page.height - 4.0, max(y0 + 9.0, min(next_y - 1.5, y0 + 14.0)))
    anchor = [x0 + 1.5, y1 - 1.0]
    return [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)], [round(anchor[0], 2), round(anchor[1], 2)]


def find_option_mark(option_label: str, line: Line, page: PageData) -> tuple[list[float] | None, bool]:
    target = normalize(option_label)
    if not target:
        return None, False

    best_word = None
    best_score = float("inf")
    for w in page.words:
        wnorm = normalize(w.text)
        if not wnorm:
            continue
        if wnorm != target and not wnorm.startswith(target) and target not in wnorm:
            continue
        score = abs(w.y0 - line.y0) * 5.0 + abs(w.x0 - line.x0)
        if score < best_score:
            best_score = score
            best_word = w

    if best_word:
        point = [round(max(6.0, best_word.x0 - 8.0), 2), round(best_word.y1 - 1.5, 2)]
        return point, True

    # Fallback: approximate inline option position from text span.
    lt = line.text
    idx = normalize(lt).find(target)
    if idx >= 0 and len(lt) > 0:
        frac = idx / len(lt)
        x = line.x0 + frac * (line.x1 - line.x0) - 7.0
        y = line.y1 - 1.5
        return [round(max(6.0, x), 2), round(y, 2)], False
    return None, False


def build_template(pdf_path: Path, form_items_path: Path) -> dict:
    with form_items_path.open("r", encoding="utf-8") as f:
        form_data = json.load(f)
    form_items = form_data.get("form_items", [])
    if not isinstance(form_items, list):
        raise RuntimeError("`form_items` missing from JSON.")

    xml_text = run_command(["pdftotext", "-bbox-layout", str(pdf_path), "-"])
    pages = parse_bbox_layout(xml_text)

    fields: list[dict] = []
    unmatched: list[dict] = []

    for index, item in enumerate(form_items, start=1):
        page_no = int(item.get("page", 0) or 0)
        question = str(item.get("question_text", "") or "").strip()
        answer_type = str(item.get("answer_type", "") or "").strip()
        qid = str(item.get("question_id", "") or "").strip()
        options = item.get("options") if isinstance(item.get("options"), list) else []

        if not question or page_no < 1 or page_no not in pages:
            unmatched.append({"index": index, "page": page_no, "question_id": qid, "question_text": question, "reason": "missing page/question"})
            continue

        line, score = choose_best_line(question, pages[page_no].lines)
        if not line or score < 0.18:
            unmatched.append(
                {
                    "index": index,
                    "page": page_no,
                    "question_id": qid,
                    "question_text": question,
                    "reason": f"no-match<{score:.2f}>",
                }
            )
            continue

        field_id = f"p{page_no:03d}_q{qid or index}"
        entry: dict = {
            "id": field_id,
            "page": page_no,
            "index": index,
            "question_id": qid,
            "question_text": question,
            "answer_type": answer_type,
            "match_score": round(score, 4),
            "label_rect": [round(line.x0, 2), round(line.y0, 2), round(line.x1, 2), round(line.y1, 2)],
        }

        if options:
            entry["field_kind"] = "choice"
            option_entries: list[dict] = []
            for opt in options:
                label = str(opt).strip()
                if not label:
                    continue
                mark, found = find_option_mark(label, line, pages[page_no])
                if mark:
                    option_entries.append({"label": label, "mark": mark, "found": found})
            if option_entries:
                entry["options"] = option_entries
            else:
                entry["field_kind"] = "text"
                rect, anchor = text_input_rect(line, pages[page_no])
                entry["input_rect"] = rect
                entry["text_anchor"] = anchor
        else:
            entry["field_kind"] = "text"
            rect, anchor = text_input_rect(line, pages[page_no])
            entry["input_rect"] = rect
            entry["text_anchor"] = anchor

        fields.append(entry)

    return {
        "source_pdf": str(pdf_path),
        "source_form_items": str(form_items_path),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "field_count": len(fields),
        "unmatched_count": len(unmatched),
        "fields": fields,
        "unmatched": unmatched,
    }


def render_preview(input_pdf: Path, template: dict, output_pdf: Path) -> None:
    doc = fitz.open(str(input_pdf))
    by_page: dict[int, list[dict]] = {}
    for f in template.get("fields", []):
        by_page.setdefault(int(f["page"]), []).append(f)

    for page_no, fields in by_page.items():
        if page_no < 1 or page_no > doc.page_count:
            continue
        page = doc[page_no - 1]
        for f in fields:
            label = f.get("label_rect")
            if isinstance(label, list) and len(label) == 4:
                page.draw_rect(fitz.Rect(*label), color=(0.18, 0.36, 0.88), width=0.5)

            if f.get("field_kind") == "text":
                rect = f.get("input_rect")
                if isinstance(rect, list) and len(rect) == 4:
                    page.draw_rect(fitz.Rect(*rect), color=(0.0, 0.55, 0.22), width=0.7)
                    page.insert_text(
                        fitz.Point(rect[0], max(8.0, rect[1] - 1.2)),
                        f["id"],
                        fontsize=5.8,
                        color=(0.0, 0.45, 0.18),
                    )
            else:
                for i, opt in enumerate(f.get("options", []), start=1):
                    mark = opt.get("mark")
                    if not (isinstance(mark, list) and len(mark) == 2):
                        continue
                    mx, my = mark
                    page.draw_rect(
                        fitz.Rect(mx - 2.6, my - 7.0, mx + 7.0, my + 1.8),
                        color=(0.88, 0.22, 0.2),
                        width=0.6,
                    )
                    page.insert_text(
                        fitz.Point(mx + 8.2, my - 0.8),
                        f"{f['id']}:{i}:{opt.get('label','')}",
                        fontsize=5.4,
                        color=(0.78, 0.18, 0.16),
                    )
    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(output_pdf))
    doc.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Build MassHealth field template from PDF + form_items JSON.")
    parser.add_argument("--pdf", required=True, help="Source PDF.")
    parser.add_argument("--form-items-json", required=True, help="JSON with form_items.")
    parser.add_argument("--out-json", required=True, help="Template JSON output.")
    parser.add_argument("--preview-pdf", help="Optional annotated preview PDF output.")
    args = parser.parse_args()

    template = build_template(Path(args.pdf), Path(args.form_items_json))
    out_json = Path(args.out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(template, indent=2), encoding="utf-8")
    print(f"Template written: {out_json}")
    print(f"Fields: {template['field_count']} | Unmatched: {template['unmatched_count']}")

    if args.preview_pdf:
        render_preview(Path(args.pdf), template, Path(args.preview_pdf))
        print(f"Preview written: {args.preview_pdf}")


if __name__ == "__main__":
    main()
