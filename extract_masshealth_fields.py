#!/usr/bin/env python3
"""
Extract key fields from Massachusetts health coverage application PDFs.

Backends:
- local_ocr: pdftoppm + tesseract
- ollama_deepseek: DeepSeek OCR model served locally by Ollama
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

DIGIT_FIX_TABLE = str.maketrans(
    {
        "O": "0",
        "o": "0",
        "I": "1",
        "l": "1",
        "|": "1",
        "S": "5",
    }
)

ZIP_FIX_TABLE = str.maketrans(
    {
        "O": "0",
        "o": "0",
        "I": "1",
        "l": "1",
        "|": "1",
        "S": "5",
        "B": "8",
        "G": "6",
        "C": "6",
        "Z": "2",
        '"': "4",
        "'": "4",
        "`": "4",
    }
)

BENCH_FIELDS = [
    "first_name",
    "middle_initial",
    "last_name",
    "date_of_birth",
    "sex",
    "ssn",
    "home_address",
    "city",
    "state",
    "zip",
    "mailing_address",
    "phone",
    "email",
    "needs_interpreter",
    "wants_help_paying",
    "application_reasons.losing_other_health_insurance",
    "application_reasons.pregnant",
    "application_reasons.disabled_or_blind",
    "application_reasons.none_of_these",
]


def log_progress(enabled: bool, message: str) -> None:
    if not enabled:
        return
    print(message, file=sys.stderr, flush=True)


def run_command(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        stderr = proc.stderr.strip()
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\n{stderr}")
    return proc.stdout


def get_pdf_page_count(pdf_path: Path) -> int:
    info = run_command(["pdfinfo", str(pdf_path)])
    m = re.search(r"(?im)^Pages:\s*(\d+)\s*$", info)
    if not m:
        raise RuntimeError("Could not determine PDF page count via pdfinfo.")
    return int(m.group(1))


def resolve_page_range(
    pdf_path: Path,
    page_from: int | None,
    page_to: int | None,
    max_pages: int | None,
) -> tuple[int, int]:
    total = get_pdf_page_count(pdf_path)
    start = page_from if page_from and page_from > 0 else 1
    end = page_to if page_to and page_to > 0 else total
    end = min(end, total)
    if start > end:
        raise RuntimeError(
            f"Invalid page range: start={start}, end={end}, total_pages={total}"
        )
    if max_pages and max_pages > 0:
        end = min(end, start + max_pages - 1)
    return start, end


def extract_pages_pdftotext(pdf_path: Path, start_page: int, end_page: int) -> list[str]:
    pages: list[str] = []
    for page in range(start_page, end_page + 1):
        page_text = run_command(
            ["pdftotext", "-f", str(page), "-l", str(page), "-layout", str(pdf_path), "-"]
        )
        pages.append(page_text.strip())
    return pages


def pdf_to_images(
    pdf_path: Path,
    dpi: int,
    output_dir: Path,
    start_page: int,
    end_page: int,
) -> list[Path]:
    prefix = output_dir / "page"
    run_command(
        [
            "pdftoppm",
            "-f",
            str(start_page),
            "-l",
            str(end_page),
            "-r",
            str(dpi),
            "-png",
            str(pdf_path),
            str(prefix),
        ]
    )
    images = sorted(output_dir.glob("page-*.png"))
    if not images:
        single_file = Path(f"{prefix}.png")
        if single_file.exists():
            images = [single_file]
    if not images:
        raise RuntimeError("No page images produced by pdftoppm.")
    return images


def extract_text_local_ocr(
    pdf_path: Path,
    dpi: int,
    page_from: int | None = None,
    page_to: int | None = None,
    max_pages: int | None = None,
    force_ocr: bool = False,
    progress: bool = False,
) -> tuple[list[str], str, list[str]]:
    start_page, end_page = resolve_page_range(
        pdf_path=pdf_path,
        page_from=page_from,
        page_to=page_to,
        max_pages=max_pages,
    )
    if not force_ocr:
        try:
            log_progress(
                progress,
                f"[local_ocr] reading text layer pages {start_page}-{end_page}...",
            )
            pages = extract_pages_pdftotext(pdf_path, start_page, end_page)
            if len("\n".join(pages).strip()) > 150:
                return pages, "pdftotext", []
        except Exception:
            pass

    with tempfile.TemporaryDirectory(prefix="masshealth_ocr_") as tmp_dir:
        log_progress(
            progress,
            f"[local_ocr] rendering pages {start_page}-{end_page} at {dpi} DPI...",
        )
        images = pdf_to_images(
            pdf_path,
            dpi,
            Path(tmp_dir),
            start_page=start_page,
            end_page=end_page,
        )
        pages: list[str] = []
        for idx, image in enumerate(images, start=1):
            log_progress(progress, f"[local_ocr] OCR page {idx}/{len(images)} ({image.name})")
            page_text = run_command(
                [
                    "tesseract",
                    str(image),
                    "stdout",
                    "--dpi",
                    str(dpi),
                    "--psm",
                    "6",
                ]
            )
            pages.append(page_text.strip())
    return pages, "local_ocr", []


def extract_text_ollama_deepseek(
    pdf_path: Path,
    dpi: int,
    model: str,
    timeout_s: int,
    page_from: int | None = None,
    page_to: int | None = None,
    max_pages: int | None = None,
    progress: bool = False,
    max_timeouts: int = 3,
    timeout_retries: int = 1,
    timeout_backoff: float = 1.8,
    fallback_local_ocr: bool = True,
) -> tuple[list[str], str, list[str]]:
    ansi_re = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
    warnings: list[str] = []

    def sanitize_ollama_output(raw: str) -> str:
        text = raw.replace("\r", "\n")
        text = ansi_re.sub("", text)
        text = re.sub(r"[\u2800-\u28FF]", "", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        lines: list[str] = []
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.lower().startswith("added image "):
                continue
            if not re.search(r"[A-Za-z0-9☑☐✓✔]", s):
                continue
            lines.append(s)
        return "\n".join(lines).strip()

    with tempfile.TemporaryDirectory(prefix="masshealth_ollama_") as tmp_dir:
        start_page, end_page = resolve_page_range(
            pdf_path=pdf_path,
            page_from=page_from,
            page_to=page_to,
            max_pages=max_pages,
        )
        images = pdf_to_images(
            pdf_path,
            dpi,
            Path(tmp_dir),
            start_page=start_page,
            end_page=end_page,
        )
        pages: list[str] = []
        timeout_count = 0
        for idx, image_path in enumerate(images, start=1):
            log_progress(
                progress,
                f"[ollama_deepseek] page {idx}/{len(images)} ({image_path.name})...",
            )
            started = time.perf_counter()
            prompt = (
                "Extract all readable text from this form image. "
                "Preserve lines and field labels. Return plain text only. "
                f"Image path: {image_path}"
            )
            proc: subprocess.CompletedProcess[str] | None = None
            page_timeout = timeout_s
            page_timed_out = False

            for attempt in range(timeout_retries + 1):
                try:
                    proc = subprocess.run(
                        [
                            "ollama",
                            "run",
                            model,
                            prompt,
                            "--nowordwrap",
                            "--hidethinking",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=int(page_timeout),
                        env={**os.environ, "TERM": "dumb"},
                    )
                    page_timed_out = False
                    break
                except subprocess.TimeoutExpired:
                    page_timed_out = True
                    warnings.append(
                        f"timeout: model '{model}' exceeded {int(page_timeout)}s on {image_path.name} (attempt {attempt + 1}/{timeout_retries + 1})"
                    )
                    log_progress(
                        progress,
                        f"[ollama_deepseek] timeout {image_path.name} attempt {attempt + 1}/{timeout_retries + 1}",
                    )
                    if attempt < timeout_retries:
                        page_timeout = max(page_timeout + 1, page_timeout * timeout_backoff)
                        continue

            if page_timed_out or proc is None:
                timeout_count += 1
                if fallback_local_ocr:
                    log_progress(
                        progress,
                        f"[ollama_deepseek] fallback local OCR for {image_path.name}",
                    )
                    try:
                        fallback_text = run_command(
                            [
                                "tesseract",
                                str(image_path),
                                "stdout",
                                "--dpi",
                                str(dpi),
                                "--psm",
                                "6",
                            ]
                        ).strip()
                        pages.append(fallback_text)
                        warnings.append(
                            f"fallback_local_ocr: used tesseract for {image_path.name}"
                        )
                    except Exception as exc:
                        pages.append("")
                        warnings.append(
                            f"fallback_local_ocr_failed: {image_path.name}: {exc}"
                        )
                else:
                    pages.append("")
                if max_timeouts > 0 and timeout_count >= max_timeouts:
                    warnings.append(
                        f"stopped early after {timeout_count} timeouts; increase --ollama-timeout-s or set --deepseek-max-timeouts 0"
                    )
                    break
                continue

            if proc.returncode != 0:
                warnings.append(
                    f"error: model '{model}' failed on {image_path.name}: "
                    f"{proc.stderr.strip()[:200]}"
                )
                pages.append("")
                continue
            page_text = sanitize_ollama_output(proc.stdout)
            pages.append(page_text)
            timeout_count = 0
            elapsed = time.perf_counter() - started
            log_progress(
                progress,
                f"[ollama_deepseek] done {image_path.name} in {elapsed:.1f}s, chars={len(page_text)}",
            )

    return pages, f"ollama_deepseek:{model}", warnings


def normalize_digits(value: str) -> str:
    return value.translate(DIGIT_FIX_TABLE)


def clean_text(value: str) -> str:
    value = value.replace("\r", "\n")
    value = value.replace("\x0c", "\n")
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def normalize_date(raw: str | None) -> str | None:
    if not raw:
        return None
    fixed = normalize_digits(raw)
    parts = re.findall(r"\d+", fixed)
    if len(parts) < 3:
        return None
    mm, dd, yyyy = parts[0], parts[1], parts[2]
    if len(yyyy) == 2:
        yyyy = f"20{yyyy}"
    return f"{int(mm):02d}/{int(dd):02d}/{yyyy}"


def normalize_ssn(raw: str | None) -> str | None:
    if not raw:
        return None
    fixed = normalize_digits(raw)
    digits = re.sub(r"\D", "", fixed)
    if len(digits) >= 9:
        digits = digits[:9]
        return f"{digits[:3]}-{digits[3:5]}-{digits[5:]}"
    return None


def normalize_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    digits = re.sub(r"\D", "", normalize_digits(raw))
    if len(digits) >= 10:
        digits = digits[:10]
        return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    return None


def normalize_zip(raw: str | None) -> str | None:
    if not raw:
        return None
    fixed = raw.translate(ZIP_FIX_TABLE)
    digits = re.sub(r"\D", "", fixed)
    if len(digits) >= 5:
        return digits[:5]
    return None


def normalize_email(raw: str | None) -> str | None:
    if not raw:
        return None
    candidate = raw.strip()
    candidate = (
        candidate.replace(" ", "")
        .replace("|", "l")
        .replace(")", "j")
        .replace("(", "")
    )
    m = re.search(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", candidate)
    return m.group(0).lower() if m else None


def split_person_blocks(text: str) -> list[tuple[int, str]]:
    markers = list(
        re.finditer(
            r"(?im)^\s*\|?\s*\d+\.\s*PERSON\s+(\d+)\b.*$",
            text,
        )
    )
    if not markers:
        return [(1, text)]

    blocks: list[tuple[int, str]] = []
    for i, marker in enumerate(markers):
        person_num = int(marker.group(1))
        start = marker.start()
        end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
        blocks.append((person_num, text[start:end].strip()))
    return blocks


def parse_yes_no_line(block: str, label: str) -> str | None:
    pattern = re.compile(rf"{label}\s*:?\s*([^\n]+)", re.IGNORECASE)
    m = pattern.search(block)
    if not m:
        return None
    line = m.group(1).lower()
    has_yes = bool(re.search(r"\b(yes|ves)\b", line))
    has_no = bool(re.search(r"\bno\b", line))
    if has_yes and not has_no:
        return "yes"
    if has_no and not has_yes:
        return "no"
    if has_yes and has_no:
        yes_pos = line.find("yes")
        ves_pos = line.find("ves")
        no_pos = line.find("no")
        candidates = [p for p in (yes_pos, ves_pos) if p != -1]
        if candidates and (no_pos == -1 or min(candidates) < no_pos):
            return "yes"
        return "no"
    checked = re.search(
        r"(\[[xv✓✔]\]|[xv✓✔])\s*(yes|ves|no)",
        line,
        re.IGNORECASE,
    )
    if checked:
        return "yes" if checked.group(2).lower() in {"yes", "ves"} else "no"
    return None


def parse_person_block(person_num: int, block: str) -> dict[str, Any]:
    result: dict[str, Any] = {"person_number": person_num}

    name_m = re.search(
        r"First\s*name\s*:\s*([A-Za-z'`\-]+)\s*"
        r"(?:Middle\s*initial\s*:\s*([A-Za-z]))?\s*"
        r"Last\s*name\s*:\s*([A-Za-z'`\-]+)",
        block,
        re.IGNORECASE,
    )
    if name_m:
        result["first_name"] = name_m.group(1)
        result["middle_initial"] = name_m.group(2)
        result["last_name"] = name_m.group(3)

    dob_m = re.search(
        r"Date\s*of\s*birth[^\n:]*:\s*([0-9OIl|/\s]{6,20})",
        block,
        re.IGNORECASE,
    )
    result["date_of_birth"] = normalize_date(dob_m.group(1) if dob_m else None)

    sex_m = re.search(r"Sex\s*:\s*([^\n]+)", block, re.IGNORECASE)
    if sex_m:
        sex_line = sex_m.group(1).lower()
        if "female" in sex_line:
            result["sex"] = "female"
        elif "male" in sex_line:
            result["sex"] = "male"

    ssn_m = re.search(
        r"Social\s*Security\s*number[^\n:]*:\s*([0-9OIlS|()\-\s]{9,24})",
        block,
        re.IGNORECASE,
    )
    result["ssn"] = normalize_ssn(ssn_m.group(1) if ssn_m else None)

    home_m = re.search(r"Home\s*address\s*:\s*([^\n]+)", block, re.IGNORECASE)
    result["home_address"] = home_m.group(1).strip() if home_m else None

    city_m = re.search(
        r"City\s*:\s*([A-Za-z .'\-]+?)\s+State[s]?\s*:?\s*([A-Za-z]{2})\s*([0-9A-Za-z\"'`|]{4,8})",
        block,
        re.IGNORECASE,
    )
    if city_m:
        result["city"] = city_m.group(1).strip()
        result["state"] = city_m.group(2).upper()
        result["zip"] = normalize_zip(city_m.group(3))

    mail_m = re.search(r"Mailing\s*address[^\n:]*:\s*([^\n]+)", block, re.IGNORECASE)
    if mail_m:
        mailing = mail_m.group(1).strip()
        if "same as home" in mailing.lower():
            result["mailing_address"] = "same as home address"
        else:
            result["mailing_address"] = mailing
    else:
        result["mailing_address"] = None

    phone_m = re.search(r"Phone\s*number\s*:\s*([^\n]+)", block, re.IGNORECASE)
    result["phone"] = normalize_phone(phone_m.group(1) if phone_m else None)

    email_m = re.search(r"Email\s*address\s*:\s*([^\n]+)", block, re.IGNORECASE)
    result["email"] = normalize_email(email_m.group(1) if email_m else None)

    result["needs_interpreter"] = parse_yes_no_line(
        block, r"Do you need an interpreter or other help\?"
    )
    result["wants_help_paying"] = parse_yes_no_line(
        block, r"Do you want help paying for health coverage\?"
    )

    reasons = {
        "losing_other_health_insurance": "Losing other health insurance",
        "pregnant": "Pregnant",
        "disabled_or_blind": "Disabled/Blind",
        "none_of_these": "None of these",
    }

    def infer_checkbox_state(line: str, label: str) -> bool | None:
        lower_line = line.lower()
        lower_label = label.lower()
        idx = lower_line.find(lower_label)
        if idx < 0:
            return None
        prefix = line[:idx]
        prefix_compact = re.sub(r"\s+", "", prefix).lower()

        if re.search(r"(✓|✔|☑|☒|\[x\]|\bx\b|©)", prefix, re.IGNORECASE):
            return True
        if re.search(r"(cj|lj|\[_\]|\[\s*\]|[o0]\b)", prefix_compact, re.IGNORECASE):
            return False
        if re.fullmatch(r"[wvx]+", prefix_compact, re.IGNORECASE):
            return True
        if not prefix_compact:
            return None
        return None

    reason_flags: dict[str, bool | None] = {}
    for key, label in reasons.items():
        line_m = re.search(rf"([^\n]*{re.escape(label)}[^\n]*)", block, re.IGNORECASE)
        if not line_m:
            reason_flags[key] = None
            continue
        line = line_m.group(1).strip()
        reason_flags[key] = infer_checkbox_state(line, label)
    result["application_reasons"] = reason_flags

    return result


def detect_form_variant(text: str) -> str:
    if "ACA-3-0325" in text:
        return "ACA-3-0325"
    if re.search(r"(?i)\bPERSON 1\b", text):
        return "legacy_masshealth"
    return "unknown"


def sanitize_line(line: str) -> str:
    line = line.replace("\t", " ")
    line = line.replace("**", "")
    line = re.sub(r"^\s*[#>\-\|]+\s*", "", line)
    line = re.sub(r"\s+", " ", line)
    return line.strip()


def is_heading_line(line: str) -> bool:
    if not line:
        return True
    if re.match(r"(?i)^(step\s+\d+|for\s+|optional:|page\s+\d+|aca-3-\d+)", line):
        return True
    if re.match(r"(?i)^(massachusetts application|supplemental nutrition)", line):
        return True
    if re.match(r"^[A-Z0-9 /&|,().-]{12,}$", line):
        return True
    return False


def looks_like_answer_line(line: str) -> bool:
    s = sanitize_line(line)
    if not s:
        return False
    if len(s) > 96:
        return False
    if s.endswith("?"):
        return False
    if re.match(r"^\d{1,2}\.\s", s):
        return False
    if is_heading_line(s):
        return False
    lower = s.lower()
    if lower in {"self", "male", "female", "yes", "no"}:
        return False
    if " yes no" in f" {lower} ":
        return False
    if re.search(
        r"\b(if yes|if no|see instructions|select up to|an example|optional|skip to question)\b",
        lower,
    ):
        return False

    if re.search(r"[☑✓✔☒]", s):
        return True
    if re.search(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", s):
        return True
    if re.search(r"\b\d{1,2}\s*/\s*\d{1,2}\s*/\s*\d{2,4}\b", s):
        return True
    if re.search(r"\(\d{3}\)\s*\d{3}[-\s]\d{4}", s):
        return True
    if re.search(r"\b\d{3}-\d{2}-\d{4}\b", s):
        return True
    if re.search(r"\b\d{5}(?:-\d{4})?\b", s):
        return True

    words = s.split()
    if 1 <= len(words) <= 6 and re.fullmatch(r"[A-Za-z0-9,'.#/\- ]+", s):
        if not re.search(r"(?i)\b(masshealth|health connector|application|benefit)\b", s):
            return True
    return False


def parse_marked_yes_no(text: str) -> str | None:
    compact = re.sub(r"\s+", " ", text).strip()
    if re.search(r"(☑|✓|✔|\[x\])\s*yes", compact, re.IGNORECASE):
        return "yes"
    if re.search(r"(☑|✓|✔|\[x\])\s*no", compact, re.IGNORECASE):
        return "no"
    if re.search(r"yes\s*(☑|✓|✔|\[x\])", compact, re.IGNORECASE):
        return "yes"
    if re.search(r"no\s*(☑|✓|✔|\[x\])", compact, re.IGNORECASE):
        return "no"
    return None


def answer_has_strong_signal(answer: str) -> bool:
    s = sanitize_line(answer)
    return bool(
        re.search(r"[☑✓✔☒]", s)
        or re.search(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", s)
        or re.search(r"\b\d{1,2}\s*/\s*\d{1,2}\s*/\s*\d{2,4}\b", s)
        or re.search(r"\(\d{3}\)\s*\d{3}[-\s]\d{4}", s)
        or re.search(r"\b\d{3}-\d{2}-\d{4}\b", s)
        or re.search(r"\b\d{5}(?:-\d{4})?\b", s)
        or re.search(r"\b\d{2,}\b", s)
    )


def is_valid_answer_for_label(label: str, answer: str) -> bool:
    ll = sanitize_line(label).lower()
    aa = sanitize_line(answer).lower()
    if not aa:
        return False
    if aa in {"self", "yes no", "yes / no", "n/a"}:
        return False
    if re.search(
        r"\b(if yes|if no|see instructions|select up to|an example|optional|skip to question)\b",
        aa,
    ):
        return False
    if re.search(
        r"\b(genderqueer|straight or heterosexual|lesbian or gay|bisexual|hispanic or latino)\b",
        aa,
    ):
        return False
    if ll.startswith("mail:") or ll.startswith("fax:") or ll.startswith("email:"):
        return False

    # Option-list questions are valid only when an explicit checked marker is captured.
    if re.search(
        r"(which best describes|which of these describes|are you of hispanic)",
        ll,
    ):
        return bool(re.search(r"(☑|✓|✔|^\s*[wvx]{1,3}\b)", answer, re.IGNORECASE))

    if answer_has_strong_signal(answer):
        return True

    if aa in {"yes", "no"}:
        return bool(re.search(r"\?\s*$|yes\s+no", ll))

    if any(
        k in ll
        for k in [
            "first name",
            "last name",
            "name here",
            "city",
            "county",
            "relationship",
            "language",
            "mailing address",
            "street address",
        ]
    ):
        return bool(re.fullmatch(r"[A-Za-z'.#,\-/ ]{1,64}", answer))

    return False


def split_compound_question_line(line: str) -> list[str]:
    matches = list(re.finditer(r"(?:\d{1,2}|[a-d])\.\s*", line, re.IGNORECASE))
    if len(matches) <= 1:
        s = line.strip()
        return [s] if s else []

    parts: list[str] = []
    for i, m in enumerate(matches):
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(line)
        chunk = line[start:end].strip()
        if chunk:
            parts.append(chunk)
    return parts


def extract_filled_entries_from_pages(page_texts: list[str]) -> list[dict[str, Any]]:
    question_re = re.compile(r"^\s*((?:\d{1,2}|[a-d]))\.\s*(.*\S)\s*$", re.IGNORECASE)
    entries: list[dict[str, Any]] = []

    for page_num, page_text in enumerate(page_texts, start=1):
        lines = [sanitize_line(line) for line in page_text.splitlines()]
        section = f"page_{page_num}"

        for idx, line in enumerate(lines):
            if re.match(r"(?i)^step\s+\d+", line):
                section = line

            # Focus on application sections that contain fillable inputs.
            if not re.match(r"(?i)^step\s+[1-7]\b", section):
                continue

            for part in split_compound_question_line(line):
                m = question_re.match(part)
                if not m:
                    continue

                qnum = m.group(1)
                label_and_maybe_answer = m.group(2).strip()
                label = label_and_maybe_answer
                answer: str | None = None

                yn_inline = parse_marked_yes_no(label_and_maybe_answer)
                if yn_inline:
                    answer = yn_inline

                # Same-line answer candidates usually appear after ":" or many spaces.
                if answer is None:
                    same_line = re.search(
                        r"^(.*?)(?::|\s{2,})([A-Za-z0-9].*)$",
                        label_and_maybe_answer,
                    )
                    if same_line:
                        label_candidate = sanitize_line(same_line.group(1))
                        value_candidate = sanitize_line(same_line.group(2))
                        if looks_like_answer_line(value_candidate):
                            label = label_candidate
                            answer = value_candidate

                if answer is None:
                    for j in range(idx + 1, min(idx + 5, len(lines))):
                        nxt = lines[j]
                        if not nxt:
                            continue
                        if question_re.match(nxt):
                            break
                        if re.match(r"(?i)^step\s+\d+", nxt):
                            break
                        yn = parse_marked_yes_no(nxt)
                        if yn:
                            answer = yn
                            break
                        if looks_like_answer_line(nxt):
                            answer = nxt
                            break

                if answer:
                    if not is_valid_answer_for_label(label, answer):
                        continue
                    entries.append(
                        {
                            "page": page_num,
                            "section": section,
                            "question": qnum,
                            "label": label,
                            "value": answer,
                        }
                    )

    # Deduplicate exact repeats from OCR artifacts.
    seen: set[tuple[int, str, str, str]] = set()
    deduped: list[dict[str, Any]] = []
    for entry in entries:
        key = (
            int(entry["page"]),
            str(entry["question"]).lower(),
            str(entry["label"]).lower(),
            str(entry["value"]).lower(),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(entry)
    return deduped


def extract_checked_options_from_pages(page_texts: list[str]) -> list[dict[str, Any]]:
    checked: list[dict[str, Any]] = []
    for page_num, page_text in enumerate(page_texts, start=1):
        for raw_line in page_text.splitlines():
            line = sanitize_line(raw_line)
            if not line:
                continue

            # Vision OCR output with explicit check marks.
            m = re.search(r"(?:☑|✓|✔)\s*([A-Za-z][A-Za-z0-9,/'() .\-]{2,})", line)
            if m:
                checked.append({"page": page_num, "option": m.group(1).strip()})
                continue

            # Tesseract often uses w/W/x prefixes for checked options.
            m2 = re.match(r"(?i)^[wvx]{1,3}\s+([A-Za-z][A-Za-z0-9,/'() .\-]{2,})$", line)
            if m2:
                checked.append({"page": page_num, "option": m2.group(1).strip()})

    seen: set[tuple[int, str]] = set()
    deduped: list[dict[str, Any]] = []
    for entry in checked:
        key = (int(entry["page"]), str(entry["option"]).lower())
        if key in seen:
            continue
        seen.add(key)
        deduped.append(entry)
    return deduped


def is_aca_fillable_label(label: str) -> bool:
    ll = sanitize_line(label).lower()
    keywords = [
        "first name",
        "last name",
        "middle name",
        "date of birth",
        "email address",
        "street address",
        "mailing address",
        "apartment",
        "unit number",
        "city",
        "state",
        "zip code",
        "zip",
        "county",
        "phone number",
        "other phone number",
        "preferred language",
        "prison or jail",
        "social security number",
        "ssn",
        "sex assigned at birth",
        "gender identity",
        "sexual orientation",
        "hispanic or latino",
        "race",
        "ethnicity",
        "relationship to",
        "are you legally married",
        "joint federal tax return",
        "dependent",
        "us citizen",
        "immigration",
        "are you living in massachusetts",
        "income",
        "deductions",
        "name here",
    ]
    return any(k in ll for k in keywords)


def filter_entries_for_variant(
    entries: list[dict[str, Any]], form_variant: str
) -> list[dict[str, Any]]:
    if form_variant != "ACA-3-0325":
        return entries
    filtered = [e for e in entries if is_aca_fillable_label(str(e.get("label", "")))]
    return filtered


def dedupe_preserve_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        key = sanitize_line(v).lower()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(sanitize_line(v))
    return out


def parse_options_from_text(text: str) -> list[str]:
    s = sanitize_line(text)
    if not s:
        return []
    options: list[str] = []

    if re.search(r"\byes\b", s, re.IGNORECASE) and re.search(r"\bno\b", s, re.IGNORECASE):
        options.extend(["Yes", "No"])

    if re.search(r"\bmale\b", s, re.IGNORECASE) and re.search(r"\bfemale\b", s, re.IGNORECASE):
        options.extend(["Male", "Female"])

    col_parts = [sanitize_line(p) for p in re.split(r"\s{2,}", s) if sanitize_line(p)]
    if len(col_parts) >= 2:
        for p in col_parts:
            if len(p) > 72:
                continue
            if re.search(r"[:?]", p):
                continue
            if re.match(r"(?i)^(if|see|optional|step|page)\b", p):
                continue
            if re.search(r"[A-Za-z]", p):
                options.append(p)

    month_parts = re.findall(
        r"\b(?:Jan\.|Feb\.|March|April|May|June|July|August|Sept\.|Oct\.|Nov\.|Dec\.)\b",
        s,
    )
    options.extend(month_parts)

    return dedupe_preserve_order(options)


def infer_answer_type(question_text: str, options: list[str]) -> str:
    q = question_text.lower()
    if options:
        if len(options) == 2 and {o.lower() for o in options} == {"yes", "no"}:
            return "single_choice_yes_no"
        if "select up to" in q or "check all that apply" in q:
            return "multi_choice"
        return "single_or_multi_choice"

    if any(
        k in q
        for k in [
            "date of birth",
            "date",
            "number",
            "zip",
            "ssn",
            "social security",
            "phone",
            "email",
            "name",
            "address",
            "city",
            "state",
            "county",
            "language",
        ]
    ):
        return "text"
    return "text_or_unknown"


def marker_is_checked(marker: str) -> bool:
    m = marker.strip()
    return m in {"x", "X", "v", "V", "✓", "✔", "☑", "/"}


def marker_is_unchecked(marker: str) -> bool:
    m = marker.strip()
    return m in {"", "_", " ", "-", "o", "O", "☐", "□"}


def normalize_option_key(value: str) -> str:
    return sanitize_line(value).lower()


def extract_marked_option_candidates(text: str) -> list[tuple[str, bool]]:
    candidates: list[tuple[str, bool]] = []
    if not text:
        return candidates

    # Pattern 1: marker before option label, e.g. "[/]Yes [_] No"
    marker_matches = list(re.finditer(r"\[\s*([^\]]?)\s*\]", text))
    for i, m in enumerate(marker_matches):
        marker = m.group(1)
        start = m.end()
        end = marker_matches[i + 1].start() if i + 1 < len(marker_matches) else len(text)
        label = sanitize_line(text[start:end])
        if not label:
            continue
        label = re.sub(r"^\W+", "", label)
        label = re.split(r"(?=\s+\(|\s+[.;])", label, maxsplit=1)[0].strip()
        words = label.split()
        if len(words) > 8:
            label = " ".join(words[:8])
        if not label:
            continue
        if marker_is_checked(marker):
            candidates.append((label, True))
        elif marker_is_unchecked(marker):
            candidates.append((label, False))

    # Pattern 2: explicit check symbol before label.
    for m in re.finditer(r"(☑|✓|✔)\s*([A-Za-z][A-Za-z0-9,/'() .\-]{1,80})", text):
        label = sanitize_line(m.group(2))
        if label:
            candidates.append((label, True))

    # Pattern 3: label before marker, e.g. "Yes [x] No [_]".
    # Apply only when marker-before-label pattern is not present to avoid conflicts.
    if not marker_matches:
        for m in re.finditer(
            r"\b([A-Za-z][A-Za-z0-9,/'() .\-]{1,40}?)\s*\[\s*([^\]]?)\s*\]",
            text,
        ):
            label = sanitize_line(m.group(1))
            marker = m.group(2)
            if not label:
                continue
            if marker_is_checked(marker):
                candidates.append((label, True))
            elif marker_is_unchecked(marker):
                candidates.append((label, False))

    # Deduplicate while preserving order.
    seen: set[tuple[str, bool]] = set()
    out: list[tuple[str, bool]] = []
    for label, checked in candidates:
        key = (normalize_option_key(label), checked)
        if key in seen:
            continue
        seen.add(key)
        out.append((label, checked))
    return out


def match_label_to_options(label: str, options: list[str]) -> str | None:
    if not options:
        return None
    lk = normalize_option_key(label)
    if not lk:
        return None

    # Exact match first.
    for opt in options:
        ok = normalize_option_key(opt)
        if not ok:
            continue
        if lk == ok:
            return opt

    # Token subset fallback ("hispanic" -> "Yes Hispanic or Latino").
    l_tokens = [t for t in lk.split() if len(t) >= 2]
    l_set = set(l_tokens)
    for opt in options:
        ok = normalize_option_key(opt)
        if not ok:
            continue
        o_set = set(t for t in ok.split() if len(t) >= 2)
        if not o_set:
            continue
        if l_set and (l_set.issubset(o_set) or o_set.issubset(l_set)):
            return opt

    # Token overlap fallback.
    l_tokens = [t for t in lk.split() if len(t) >= 2]
    best_opt: str | None = None
    best_score = 0.0
    for opt in options:
        ok = normalize_option_key(opt)
        if not ok:
            continue
        o_tokens = set(t for t in ok.split() if len(t) >= 2)
        if not o_tokens:
            continue
        overlap = sum(1 for t in l_tokens if t in o_tokens) / max(1, len(l_tokens))
        if overlap > best_score:
            best_score = overlap
            best_opt = opt
    return best_opt if best_score >= 0.5 else None


def infer_value_from_question_text(
    question_text: str,
    options: list[str],
    answer_type: str,
) -> Any | None:
    marked = extract_marked_option_candidates(question_text)
    checked_labels = [label for label, is_checked in marked if is_checked]
    if checked_labels:
        matched: list[str] = []
        if options:
            for label in checked_labels:
                opt = match_label_to_options(label, options)
                if opt and opt not in matched:
                    matched.append(opt)
        else:
            for label in checked_labels:
                if label not in matched:
                    matched.append(label)

        if matched:
            if answer_type in {"multi_choice"}:
                return matched
            return matched[0]

    # Secondary inference for yes/no when options exist but label extraction was noisy.
    if options and {normalize_option_key(o) for o in options} == {"yes", "no"}:
        if re.search(r"\[\s*[/xv✓✔☑]\s*\]\s*yes", question_text, re.IGNORECASE):
            return "Yes"
        if re.search(r"\[\s*[/xv✓✔☑]\s*\]\s*no", question_text, re.IGNORECASE):
            return "No"
    return None


def attach_values_to_form_items(
    form_items: list[dict[str, Any]],
    filled_entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    # Build fast lookup by page + question id.
    by_page_qid: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for entry in filled_entries:
        page = int(entry.get("page", 0))
        qid = str(entry.get("question", "")).strip().lower()
        by_page_qid.setdefault((page, qid), []).append(entry)

    enriched: list[dict[str, Any]] = []
    for item in form_items:
        page = int(item.get("page", 0))
        qid = str(item.get("question_id", "")).strip().lower()
        qtext = str(item.get("question_text", ""))
        options = item.get("options", []) if isinstance(item.get("options"), list) else []
        answer_type = str(item.get("answer_type", ""))

        value = infer_value_from_question_text(qtext, options, answer_type)

        if value is None:
            matches = by_page_qid.get((page, qid), [])
            if matches:
                # Keep first detected value for deterministic output.
                first_val = str(matches[0].get("value", "")).strip()
                value = first_val if first_val else None

        updated = dict(item)
        updated["value"] = value
        enriched.append(updated)
    return enriched


def extract_form_items(page_texts: list[str], page_number_offset: int = 0) -> list[dict[str, Any]]:
    question_re = re.compile(r"^\s*((?:\d{1,2}|[a-d]))\.\s*(.*\S)\s*$", re.IGNORECASE)
    items: list[dict[str, Any]] = []

    for i, page_text in enumerate(page_texts, start=1):
        page_number = page_number_offset + i
        lines = [sanitize_line(line) for line in page_text.splitlines()]
        section = f"page_{page_number}"

        for idx, line in enumerate(lines):
            if re.match(r"(?i)^step\s+\d+", line):
                section = line

            parts = split_compound_question_line(line)
            for part in parts:
                m = question_re.match(part)
                if not m:
                    continue
                qid = m.group(1)
                qtext = sanitize_line(m.group(2))
                if not qtext:
                    continue
                if re.match(r"(?i)^step\s+\d+", line) and re.search(
                    r"(?i)\btell us about\b", qtext
                ):
                    continue

                context: list[str] = []
                for j in range(idx + 1, min(idx + 8, len(lines))):
                    nxt = lines[j]
                    if not nxt:
                        continue
                    if re.match(r"(?i)^step\s+\d+", nxt):
                        break
                    if question_re.match(nxt):
                        break
                    context.append(nxt)

                options = parse_options_from_text(qtext)
                for c in context:
                    options.extend(parse_options_from_text(c))
                options = dedupe_preserve_order(options)

                items.append(
                    {
                        "page": page_number,
                        "section": section,
                        "question_id": qid,
                        "question_text": qtext,
                        "answer_type": infer_answer_type(qtext, options),
                        "options": options,
                    }
                )

    # Deduplicate by page + question_id + text.
    seen: set[tuple[int, str, str]] = set()
    deduped: list[dict[str, Any]] = []
    for item in items:
        key = (
            int(item["page"]),
            str(item["question_id"]).lower(),
            str(item["question_text"]).lower(),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def enrich_aca_form_items(form_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    enriched = [dict(item) for item in form_items]

    def has_q(page: int, section: str, qid: str) -> bool:
        return any(
            int(it.get("page", 0)) == page
            and str(it.get("section", "")) == section
            and str(it.get("question_id", "")).lower() == qid.lower()
            for it in enriched
        )

    additions: list[dict[str, Any]] = []
    for item in enriched:
        page = int(item.get("page", 0))
        section = str(item.get("section", ""))
        qid = str(item.get("question_id", ""))
        qtext = str(item.get("question_text", "")).lower()

        if qid == "6" and "city" in qtext and not has_q(page, section, "7"):
            additions.append(
                {
                    "page": page,
                    "section": section,
                    "question_id": "7",
                    "question_text": "State",
                    "answer_type": "text",
                    "options": [],
                }
            )
        if qid == "12" and "city" in qtext and not has_q(page, section, "13"):
            additions.append(
                {
                    "page": page,
                    "section": section,
                    "question_id": "13",
                    "question_text": "State",
                    "answer_type": "text",
                    "options": [],
                }
            )
        if qid == "18" and qtext.startswith("of people listed"):
            item["question_text"] = "# of people listed on the application"
            item["answer_type"] = "text"

    enriched.extend(additions)
    def qsort_key(qid: str) -> tuple[int, int | str]:
        q = qid.strip().lower()
        if q.isdigit():
            return (0, int(q))
        if len(q) == 1 and q.isalpha():
            return (1, ord(q))
        return (2, q)

    enriched.sort(
        key=lambda it: (
            int(it.get("page", 0)),
            str(it.get("section", "")),
            qsort_key(str(it.get("question_id", ""))),
        )
    )
    return enriched


def build_normalized_field_map(
    filled_entries: list[dict[str, Any]], checked_options: list[dict[str, Any]]
) -> dict[str, Any]:
    keyword_map = {
        "full_name": ["first name, middle name, last name", "first name"],
        "date_of_birth": ["date of birth"],
        "email": ["email address"],
        "street_address": ["street address", "home address"],
        "apartment_unit": ["apartment", "unit number"],
        "city": ["city"],
        "state": ["state"],
        "zip_code": ["zip code", "zip"],
        "county": ["county"],
        "mailing_address": ["mailing address"],
        "phone_number": ["phone number"],
        "other_phone_number": ["other phone number"],
        "preferred_language": ["preferred language"],
        "ssn": ["social security number", "ssn"],
    }

    normalized: dict[str, list[str]] = {k: [] for k in keyword_map}
    for entry in filled_entries:
        label = str(entry.get("label", "")).lower()
        value = str(entry.get("value", "")).strip()
        if not value:
            continue
        for key, phrases in keyword_map.items():
            if any(p in label for p in phrases):
                if value not in normalized[key]:
                    normalized[key].append(value)

    output: dict[str, Any] = {
        key: vals for key, vals in normalized.items() if vals
    }
    if checked_options:
        output["checked_options"] = [c["option"] for c in checked_options]
    return output


def parse_masshealth_fields(page_texts: list[str], page_number_offset: int = 0) -> dict[str, Any]:
    joined = clean_text("\n\n".join(page_texts))
    variant = detect_form_variant(joined)
    people = [] if variant == "ACA-3-0325" else [
        parse_person_block(n, b) for n, b in split_person_blocks(joined)
    ]

    filled_entries = filter_entries_for_variant(
        extract_filled_entries_from_pages(page_texts), variant
    )
    checked_options = extract_checked_options_from_pages(page_texts)
    form_items = extract_form_items(page_texts, page_number_offset=page_number_offset)
    if variant == "ACA-3-0325":
        form_items = enrich_aca_form_items(form_items)
    form_items = attach_values_to_form_items(form_items, filled_entries)

    return {
        "form_variant": variant,
        "people": people,
        "form_items": form_items,
        "filled_entries": filled_entries,
        "checked_options": checked_options,
        "normalized_fields": build_normalized_field_map(filled_entries, checked_options),
    }


def get_value_by_path(data: dict[str, Any], path: str) -> Any:
    cur: Any = data
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def evaluate_first_person(
    extracted: dict[str, Any], expected: dict[str, Any] | None
) -> dict[str, float | None]:
    people = extracted.get("people", [])
    person = people[0] if people else {}

    non_null = 0
    for field in BENCH_FIELDS:
        if get_value_by_path(person, field) is not None:
            non_null += 1
    completeness = (100.0 * non_null / len(BENCH_FIELDS)) if BENCH_FIELDS else 0.0

    if expected is None:
        return {"completeness_pct": completeness, "exact_match_pct": None}

    expected_non_null_fields = [
        f for f in BENCH_FIELDS if get_value_by_path(expected, f) is not None
    ]
    if not expected_non_null_fields:
        return {"completeness_pct": completeness, "exact_match_pct": None}

    matched = 0
    for field in expected_non_null_fields:
        actual = get_value_by_path(person, field)
        target = get_value_by_path(expected, field)
        if isinstance(actual, str) and isinstance(target, str):
            if actual.strip().lower() == target.strip().lower():
                matched += 1
        elif actual == target:
            matched += 1
    exact = 100.0 * matched / len(expected_non_null_fields)
    return {"completeness_pct": completeness, "exact_match_pct": exact}


def extract_with_engine(
    pdf_path: Path,
    engine: str,
    dpi: int,
    ollama_model: str,
    ollama_timeout_s: int,
    page_from: int | None = None,
    page_to: int | None = None,
    max_pages: int | None = None,
    force_ocr: bool = False,
    progress: bool = False,
    deepseek_max_timeouts: int = 0,
    deepseek_timeout_retries: int = 1,
    deepseek_timeout_backoff: float = 1.8,
    deepseek_fallback_local_ocr: bool = True,
) -> dict[str, Any]:
    page_start = page_from if page_from and page_from > 0 else 1
    if engine == "local_ocr":
        page_texts, method, warnings = extract_text_local_ocr(
            pdf_path=pdf_path,
            dpi=dpi,
            page_from=page_from,
            page_to=page_to,
            max_pages=max_pages,
            force_ocr=force_ocr,
            progress=progress,
        )
    elif engine == "ollama_deepseek":
        page_texts, method, warnings = extract_text_ollama_deepseek(
            pdf_path=pdf_path,
            dpi=dpi,
            model=ollama_model,
            timeout_s=ollama_timeout_s,
            page_from=page_from,
            page_to=page_to,
            max_pages=max_pages,
            progress=progress,
            max_timeouts=deepseek_max_timeouts,
            timeout_retries=deepseek_timeout_retries,
            timeout_backoff=deepseek_timeout_backoff,
            fallback_local_ocr=deepseek_fallback_local_ocr,
        )
    else:
        raise ValueError(f"Unsupported engine: {engine}")

    data = parse_masshealth_fields(page_texts, page_number_offset=page_start - 1)
    # ACA-3 forms often have a static text layer with no filled-in answers.
    # If no fill entries were found, retry local OCR using rendered images.
    if (
        engine == "local_ocr"
        and method == "pdftotext"
        and data.get("form_variant") == "ACA-3-0325"
        and not data.get("filled_entries")
        and not force_ocr
    ):
        log_progress(
            progress,
            "[local_ocr] no fill data found in text layer; retrying with forced image OCR...",
        )
        page_texts, method, ocr_warnings = extract_text_local_ocr(
            pdf_path=pdf_path,
            dpi=dpi,
            page_from=page_from,
            page_to=page_to,
            max_pages=max_pages,
            force_ocr=True,
            progress=progress,
        )
        warnings = [*warnings, *ocr_warnings]
        data = parse_masshealth_fields(page_texts, page_number_offset=page_start - 1)

    data["extraction_method"] = method
    data["engine"] = engine
    data["page_count_processed"] = len(page_texts)
    data["raw_pages"] = page_texts
    data["raw_text"] = "\n\n".join(page_texts)
    if warnings:
        data["warnings"] = warnings
    return data


def run_benchmark(
    pdf_path: Path,
    dpi: int,
    runs: int,
    ollama_model: str,
    ollama_timeout_s: int,
    expected: dict[str, Any] | None,
    page_from: int | None = None,
    page_to: int | None = None,
    max_pages: int | None = None,
    force_ocr: bool = False,
    progress: bool = False,
    deepseek_max_timeouts: int = 0,
    deepseek_timeout_retries: int = 1,
    deepseek_timeout_backoff: float = 1.8,
    deepseek_fallback_local_ocr: bool = True,
) -> dict[str, Any]:
    engines = ["local_ocr", "ollama_deepseek"]
    matrix: list[dict[str, Any]] = []

    for engine in engines:
        latencies: list[float] = []
        completeness_scores: list[float] = []
        exact_scores: list[float] = []

        for _ in range(runs):
            start = time.perf_counter()
            data = extract_with_engine(
                pdf_path=pdf_path,
                engine=engine,
                dpi=dpi,
                ollama_model=ollama_model,
                ollama_timeout_s=ollama_timeout_s,
                page_from=page_from,
                page_to=page_to,
                max_pages=max_pages,
                force_ocr=force_ocr,
                progress=progress,
                deepseek_max_timeouts=deepseek_max_timeouts,
                deepseek_timeout_retries=deepseek_timeout_retries,
                deepseek_timeout_backoff=deepseek_timeout_backoff,
                deepseek_fallback_local_ocr=deepseek_fallback_local_ocr,
            )
            elapsed = time.perf_counter() - start
            latencies.append(elapsed)

            score = evaluate_first_person(data, expected)
            completeness_scores.append(float(score["completeness_pct"] or 0.0))
            if score["exact_match_pct"] is not None:
                exact_scores.append(float(score["exact_match_pct"]))

        row = {
            "engine": engine,
            "avg_latency_s": round(sum(latencies) / len(latencies), 3),
            "min_latency_s": round(min(latencies), 3),
            "max_latency_s": round(max(latencies), 3),
            "avg_completeness_pct": round(
                sum(completeness_scores) / len(completeness_scores), 1
            ),
            "avg_exact_match_pct": (
                round(sum(exact_scores) / len(exact_scores), 1) if exact_scores else None
            ),
            "runs": runs,
        }
        matrix.append(row)

    return {
        "benchmark": {
            "runs": runs,
            "pdf": str(pdf_path),
            "matrix": matrix,
        }
    }


def render_matrix_table(matrix: list[dict[str, Any]]) -> str:
    header = (
        "| Engine | Avg Latency (s) | Min (s) | Max (s) | "
        "Avg Completeness (%) | Avg Exact Match (%) |\n"
        "|---|---:|---:|---:|---:|---:|"
    )
    rows = []
    for row in matrix:
        exact = (
            f"{row['avg_exact_match_pct']:.1f}"
            if row["avg_exact_match_pct"] is not None
            else "n/a"
        )
        rows.append(
            "| {engine} | {avg_latency_s:.3f} | {min_latency_s:.3f} | "
            "{max_latency_s:.3f} | {avg_completeness_pct:.1f} | {exact} |".format(
                engine=row["engine"],
                avg_latency_s=row["avg_latency_s"],
                min_latency_s=row["min_latency_s"],
                max_latency_s=row["max_latency_s"],
                avg_completeness_pct=row["avg_completeness_pct"],
                exact=exact,
            )
        )
    return "\n".join([header, *rows])


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract key fields from a MassHealth application PDF."
    )
    parser.add_argument("pdf", type=Path, help="Path to input PDF")
    parser.add_argument("--dpi", type=int, default=300, help="OCR DPI (default: 300)")
    parser.add_argument(
        "--engine",
        choices=["local_ocr", "ollama_deepseek"],
        default="local_ocr",
        help="Extraction engine (default: local_ocr)",
    )
    parser.add_argument(
        "--ollama-model",
        default="deepseek-ocr:latest",
        help="Ollama model tag for --engine ollama_deepseek",
    )
    parser.add_argument(
        "--ollama-timeout-s",
        type=int,
        default=60,
        help="Timeout in seconds for each Ollama page request",
    )
    parser.add_argument(
        "--deepseek-max-timeouts",
        type=int,
        default=0,
        help="Stop DeepSeek early after this many page timeouts (0 = never stop early)",
    )
    parser.add_argument(
        "--deepseek-timeout-retries",
        type=int,
        default=1,
        help="Retries per page when DeepSeek times out (default: 1)",
    )
    parser.add_argument(
        "--deepseek-timeout-backoff",
        type=float,
        default=1.8,
        help="Timeout multiplier for DeepSeek retry attempts (default: 1.8)",
    )
    parser.add_argument(
        "--no-deepseek-fallback-local-ocr",
        action="store_true",
        help="Disable automatic local Tesseract fallback when DeepSeek page times out",
    )
    parser.add_argument(
        "--force-ocr",
        action="store_true",
        help="Force image OCR for local engine instead of using text layer",
    )
    parser.add_argument(
        "--progress",
        action="store_true",
        help="Print per-page progress logs to stderr",
    )
    parser.add_argument(
        "--page-from",
        type=int,
        help="First page to process (1-based, default: 1)",
    )
    parser.add_argument(
        "--page-to",
        type=int,
        help="Last page to process (1-based, default: final page)",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        help="Maximum number of pages to process from --page-from",
    )
    parser.add_argument(
        "--include-ocr-text",
        action="store_true",
        help="Include raw OCR/model text in output JSON",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Optional output file (default: stdout)",
    )
    parser.add_argument(
        "--benchmark",
        action="store_true",
        help="Run both engines and emit a performance matrix",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=3,
        help="Benchmark runs per engine (default: 3)",
    )
    parser.add_argument(
        "--expected-json",
        type=Path,
        help=(
            "Optional expected first-person JSON for exact-match scoring "
            "(for benchmark mode)"
        ),
    )
    args = parser.parse_args()

    if not args.pdf.exists():
        print(f"Input file not found: {args.pdf}", file=sys.stderr)
        return 2

    expected: dict[str, Any] | None = None
    if args.expected_json:
        expected = json.loads(args.expected_json.read_text(encoding="utf-8"))

    try:
        if args.benchmark:
            result = run_benchmark(
                pdf_path=args.pdf,
                dpi=args.dpi,
                runs=args.runs,
                ollama_model=args.ollama_model,
                ollama_timeout_s=args.ollama_timeout_s,
                expected=expected,
                page_from=args.page_from,
                page_to=args.page_to,
                max_pages=args.max_pages,
                force_ocr=args.force_ocr,
                progress=args.progress,
                deepseek_max_timeouts=args.deepseek_max_timeouts,
                deepseek_timeout_retries=args.deepseek_timeout_retries,
                deepseek_timeout_backoff=args.deepseek_timeout_backoff,
                deepseek_fallback_local_ocr=not args.no_deepseek_fallback_local_ocr,
            )
            matrix = result["benchmark"]["matrix"]
            result["benchmark"]["matrix_markdown"] = render_matrix_table(matrix)
        else:
            result = extract_with_engine(
                pdf_path=args.pdf,
                engine=args.engine,
                dpi=args.dpi,
                ollama_model=args.ollama_model,
                ollama_timeout_s=args.ollama_timeout_s,
                page_from=args.page_from,
                page_to=args.page_to,
                max_pages=args.max_pages,
                force_ocr=args.force_ocr,
                progress=args.progress,
                deepseek_max_timeouts=args.deepseek_max_timeouts,
                deepseek_timeout_retries=args.deepseek_timeout_retries,
                deepseek_timeout_backoff=args.deepseek_timeout_backoff,
                deepseek_fallback_local_ocr=not args.no_deepseek_fallback_local_ocr,
            )
            if not args.include_ocr_text:
                result.pop("raw_text", None)
                result.pop("raw_pages", None)
    except Exception as exc:
        print(f"Extraction failed: {exc}", file=sys.stderr)
        return 1

    payload = json.dumps(result, indent=2, ensure_ascii=True)
    if args.output:
        args.output.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
