#!/usr/bin/env python3
"""Fill Acrobat Prepare Form fields with sample data."""

from __future__ import annotations

import argparse
import re
from collections import defaultdict
from pathlib import Path

import fitz


MONTH_LABELS = {
    "jan",
    "feb",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "sept",
    "oct",
    "nov",
    "dec",
}

FREQ_LABELS = {"weekly", "every 2 weeks", "twice a month", "monthly", "quarterly", "yearly"}


def norm(text: str) -> str:
    s = re.sub(r"_\d+$", "", (text or "").strip().lower())
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def sample_text(field_name: str, idx: int) -> str:
    n = norm(field_name)
    rules: list[tuple[tuple[str, ...], str]] = [
        (("first name", "last name"), "Alex M Carter"),
        (("date of birth",), "07/14/1991"),
        (("expected due date",), "11/20/2026"),
        (("status award date",), "02/14/2024"),
        (("income effective date",), "03/01/2026"),
        (("passport", "expiration"), "09/30/2028"),
        (("email",), "alex.carter@example.com"),
        (("street address",), "123 Maple Street"),
        (("mailing address",), "PO Box 9021"),
        (("apartment",), "Unit 4B"),
        (("city",), "Boston"),
        (("state",), "MA"),
        (("zip",), "02118"),
        (("county",), "Suffolk"),
        (("phone",), "(617) 555-0198"),
        (("federal tax id",), "12-3456789"),
        (("social security",), "123-45-6789"),
        (("alien number",), "A209384756"),
        (("document id",), "DOC-998271"),
        (("country",), "Canada"),
        (("language",), "English"),
        (("spouse", "name"), "Jamie Carter 08/19/1990"),
        (("dependents",), "Taylor Carter 04/02/2016"),
        (("how are you related",), "Self"),
        (("organization name",), "Community Health Partners"),
        (("organization identification",), "ORG-44891"),
        (("organization phone",), "(617) 555-0123"),
        (("employer",), "Acme Services LLC"),
        (("wages",), "2450"),
        (("employment each month",), "2450"),
        (("profit",), "300"),
        (("hours worked",), "40"),
        (("how often",), "Monthly"),
        (("how many babies",), "1"),
        (("in what state were you in foster care",), "Massachusetts"),
        (("social security benefits",), "450"),
        (("signature",), "Alex Carter"),
    ]
    for terms, value in rules:
        if all(t in n for t in terms):
            return value

    if n.startswith("undefined"):
        return "N/A"
    if "page " in n:
        return ""
    if len(n) > 90 and "if yes" not in n and "if no" not in n:
        return ""
    if "date" in n:
        return "03/01/2026"
    if "name" in n:
        return "Alex Carter"
    if "number" in n or " id" in n:
        return "10024571"
    return f"Sample {idx}"


def choose_checkbox_group(widgets: list[fitz.Widget]) -> set[int]:
    labels = [norm(w.field_name or "") for w in widgets]
    chosen: set[int] = set()

    def pick_first(predicate) -> int | None:
        for i, label in enumerate(labels):
            if predicate(label):
                return i
        return None

    if any(l in MONTH_LABELS for l in labels):
        for i, label in enumerate(labels):
            if label in {"march", "april"}:
                chosen.add(i)
        return chosen

    if any(l in FREQ_LABELS for l in labels):
        i = pick_first(lambda l: l == "monthly")
        if i is None:
            i = pick_first(lambda l: l in FREQ_LABELS)
        if i is not None:
            chosen.add(i)
        return chosen

    if ("male" in labels and "female" in labels) or any("transgender" in l for l in labels):
        i = pick_first(lambda l: l == "male")
        if i is None:
            i = pick_first(lambda l: l.startswith("male"))
        if i is not None:
            chosen.add(i)
        return chosen

    if any("straight or heterosexual" in l for l in labels):
        i = pick_first(lambda l: "straight or heterosexual" in l)
        if i is not None:
            chosen.add(i)
        return chosen

    has_yes = any(l.startswith("yes") or l == "yes" for l in labels)
    has_no = any(l.startswith("no") or l == "no" for l in labels)
    if has_yes and has_no:
        # Prefer Yes unless question implies negative answer.
        if any("pregnant" in l for l in labels):
            i = pick_first(lambda l: l.startswith("no"))
        else:
            i = pick_first(lambda l: l.startswith("yes"))
        if i is not None:
            chosen.add(i)
        return chosen

    filtered = [i for i, l in enumerate(labels) if "dont know" not in l and "choose not to answer" not in l]
    if filtered:
        chosen.add(filtered[0])
    elif widgets:
        chosen.add(0)
    return chosen


def fill_pdf(input_pdf: Path, output_pdf: Path) -> tuple[int, int, int]:
    doc = fitz.open(str(input_pdf))

    text_count = 0
    checkbox_count = 0
    radio_count = 0

    # 1) Fill text fields.
    text_idx = 1
    for page in doc:
        for w in list(page.widgets() or []):
            if w.field_type_string != "Text":
                continue
            value = sample_text(w.field_name or "", text_idx)
            text_idx += 1
            if value == "":
                continue
            w.field_value = value
            w.update()
            text_count += 1

    # 2) Fill checkboxes by horizontal-row groups.
    for page in doc:
        checks = [w for w in list(page.widgets() or []) if w.field_type_string == "CheckBox"]
        groups: dict[int, list[fitz.Widget]] = defaultdict(list)
        for w in checks:
            yc = (w.rect.y0 + w.rect.y1) / 2.0
            groups[int(round(yc / 12.0))].append(w)

        for grp in groups.values():
            for w in grp:
                w.field_value = "Off"
                w.update()
            chosen_idx = choose_checkbox_group(grp)
            for idx in chosen_idx:
                if 0 <= idx < len(grp):
                    on = grp[idx].on_state() or "On"
                    grp[idx].field_value = on
                    grp[idx].update()
                    checkbox_count += 1

    # 3) Fill radio groups.
    for page in doc:
        radios = [w for w in list(page.widgets() or []) if w.field_type_string == "RadioButton"]
        by_name: dict[str, list[fitz.Widget]] = defaultdict(list)
        for w in radios:
            by_name[w.field_name or "radio_group"].append(w)

        for rgroup in by_name.values():
            chosen = None
            for w in rgroup:
                on_state = norm(w.on_state() or "")
                if "yes" in on_state:
                    chosen = w
                    break
            if chosen is None and rgroup:
                chosen = rgroup[0]

            for w in rgroup:
                w.field_value = "Off"
                w.update()
            if chosen is not None:
                chosen.field_value = chosen.on_state()
                chosen.update()
                radio_count += 1

    doc.save(str(output_pdf))
    doc.close()
    return text_count, checkbox_count, radio_count


def main() -> None:
    parser = argparse.ArgumentParser(description="Fill Acrobat template PDF fields with sample data.")
    parser.add_argument("--pdf", required=True, help="Input template PDF")
    parser.add_argument("--output", required=True, help="Output filled PDF")
    args = parser.parse_args()

    text_count, checkbox_count, radio_count = fill_pdf(Path(args.pdf), Path(args.output))
    print(f"Output: {args.output}")
    print(f"Filled text fields: {text_count}")
    print(f"Checked boxes: {checkbox_count}")
    print(f"Selected radio groups: {radio_count}")


if __name__ == "__main__":
    main()
