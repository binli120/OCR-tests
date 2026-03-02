#!/usr/bin/env python3
"""Fill a non-interactive MassHealth PDF from a prebuilt field template JSON."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import fitz


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", text.lower())).strip()


def choose_option(question_text: str, options: list[str]) -> str:
    q = normalize(question_text)
    opts = [o.strip() for o in options if isinstance(o, str) and o.strip()]
    if not opts:
        return ""
    low = {normalize(o): o for o in opts}
    keys = set(low.keys())
    if "male" in keys and "female" in keys:
        return low["male"]
    if "yes" in keys and "no" in keys:
        if "pregnant" in q:
            return low["no"]
        return low["yes"]
    for o in opts:
        n = normalize(o)
        if "none of these" in n or n == "none":
            continue
        return o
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Fill MassHealth PDF from template.")
    parser.add_argument("--pdf", required=True, help="Input PDF.")
    parser.add_argument("--template-json", required=True, help="Template JSON built by build_masshealth_field_template.py.")
    parser.add_argument("--output", required=True, help="Output PDF path.")
    parser.add_argument(
        "--font-file",
        default="/System/Library/Fonts/Supplemental/Bradley Hand Bold.ttf",
        help="Handwriting-like font file path.",
    )
    args = parser.parse_args()

    template = json.loads(Path(args.template_json).read_text(encoding="utf-8"))
    fields = template.get("fields", [])

    doc = fitz.open(args.pdf)
    placed_text = 0
    placed_checks = 0
    skipped = 0

    for idx, field in enumerate(fields, start=1):
        page_no = int(field.get("page", 0) or 0)
        if page_no < 1 or page_no > doc.page_count:
            skipped += 1
            continue
        page = doc[page_no - 1]

        kind = field.get("field_kind", "text")
        question_text = str(field.get("question_text", "") or "")

        if kind == "choice":
            opts = field.get("options", [])
            labels = [str(o.get("label", "")).strip() for o in opts if isinstance(o, dict)]
            selected = choose_option(question_text, labels)
            selected_opt = None
            for o in opts:
                if normalize(str(o.get("label", ""))) == normalize(selected):
                    selected_opt = o
                    break
            if not selected_opt:
                skipped += 1
                continue
            mark = selected_opt.get("mark")
            if not (isinstance(mark, list) and len(mark) == 2):
                skipped += 1
                continue
            page.insert_text(
                fitz.Point(float(mark[0]), float(mark[1])),
                "x",
                fontname="F0",
                fontfile=args.font_file,
                fontsize=11,
                color=(0.08, 0.08, 0.08),
            )
            placed_checks += 1
            continue

        anchor = field.get("text_anchor")
        if not (isinstance(anchor, list) and len(anchor) == 2):
            skipped += 1
            continue
        answer = sample_answer(question_text, idx, page_no)
        page.insert_text(
            fitz.Point(float(anchor[0]), float(anchor[1])),
            answer,
            fontname="F0",
            fontfile=args.font_file,
            fontsize=8.8,
            color=(0.08, 0.08, 0.08),
        )
        placed_text += 1

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out))
    doc.close()
    print(f"Output: {out}")
    print(f"Placed text: {placed_text} | Placed checks: {placed_checks} | Skipped: {skipped}")


if __name__ == "__main__":
    main()
